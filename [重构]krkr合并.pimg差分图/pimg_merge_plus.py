#!/usr/bin/env python3
"""pimg-merge — PIMG/PSB 分层 CG 批量合并
   python pimg_merge.py <目标目录|文件|*> <输出目录> [-j 8]
   python pimg_merge.py ev106a.pimg --why
   python pimg_merge.py --selftest
"""
import argparse, atexit, glob, io, json, os, re, shutil, signal, subprocess, sys, tempfile, time
from collections import Counter
from pathlib import Path

__version__ = "1.0.2"

try:
    from PIL import Image, features
except ImportError:
    sys.exit("需要 Pillow:  pip install pillow")

TOOLS = ["psb-dump", "psb-resources", "psb-roundtrip", "psb-normalize", "psb-parts", "emote-loader"]
LIBS = ["libamadeus_emote_loader.so"]
CACHE = Path(tempfile.gettempdir()) / "pimg-merge"
SIG = re.compile(rb"RIFF.{4}WEBP|\x89PNG\r\n\x1a\n", re.S)
STOP = False
_CHILDREN = []

u16 = lambda b, o: int.from_bytes(b[o:o + 2], "little")
u32 = lambda b, o: int.from_bytes(b[o:o + 4], "little")
iv = lambda v, d=0: v if isinstance(v, int) else d


def _kill_children():
    for p in _CHILDREN:
        try:
            if p.is_alive(): p.terminate()
        except Exception: pass


atexit.register(_kill_children)


def run(cmd, cwd, env, timeout=900):
    try:
        p = subprocess.run(cmd, cwd=str(cwd), env=env, timeout=timeout,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        return p.returncode, p.stdout, p.stderr
    except Exception as e:
        return -1, b"", str(e).encode()


def norm(o):
    """递归 strip JSON 的键与字符串值（兼容带空格的 dump）"""
    if isinstance(o, dict):
        return {(k.strip() if isinstance(k, str) else k): norm(v) for k, v in o.items()}
    if isinstance(o, list): return [norm(x) for x in o]
    if isinstance(o, str): return o.strip()
    return o


# ═════════ 二进制定位 ═════════
def payload_zip():
    import zipfile
    p = Path(__file__)
    for q in [p] + list(p.parents):
        if q.is_file() and zipfile.is_zipfile(q): return q
    return None


def resolve_bins(explicit):
    here = Path(__file__).parent
    src = None
    for d in [explicit, os.environ.get("PIMG_BIN_DIR"), here / "bin", here,
              Path.home() / "amadeus-emote-loader/target/release"]:
        if d and Path(d).is_dir() and any((Path(d) / t).is_file() for t in TOOLS):
            src = Path(d); break
    z = payload_zip()
    if src is None and z:
        import zipfile
        with zipfile.ZipFile(z) as zf:
            ns = [n for n in zf.namelist() if n.startswith("bin/")]
            if ns:
                key = "%x" % (z.stat().st_size ^ int(z.stat().st_mtime))
                dst = CACHE / ("payload-" + key)
                if not dst.is_dir():
                    dst.mkdir(parents=True, exist_ok=True)
                    for n in ns: (dst / Path(n).name).write_bytes(zf.read(n))
                src = dst
    if src is None: return {}, {}
    need = [f for f in TOOLS + LIBS if (src / f).is_file()]
    use = src
    if str(src).startswith(("/storage", "/sdcard", "/mnt")) or \
       not os.access(src / need[0], os.X_OK):
        key = "%x" % sum((src / f).stat().st_size for f in need)
        use = CACHE / ("bin-" + key); use.mkdir(parents=True, exist_ok=True)
        for f in need:
            t = use / f
            if not t.is_file() or t.stat().st_size != (src / f).stat().st_size:
                shutil.copyfile(src / f, t)
            try: t.chmod(0o755)
            except OSError: pass
    env = dict(os.environ)
    env["LD_LIBRARY_PATH"] = str(use) + os.pathsep + env.get("LD_LIBRARY_PATH", "")
    return {f: str(use / f) for f in need}, env


# ═════════ PSB 头部 / 资源表 ═════════
def sections(b):
    if b[:4] != b"PSB\0" or len(b) < 0x28: return None
    H = dict(names=u32(b, 0x0C), strtab=u32(b, 0x10), strings=u32(b, 0x14),
             roff=u32(b, 0x18), rsz=u32(b, 0x1C), raw=u32(b, 0x20), root=u32(b, 0x24))
    if not (H["names"] == 40 and 40 < H["root"] < H["strtab"] < H["strings"]
            < H["roff"] < H["rsz"] < H["raw"] <= len(b)): return None
    return H


def read_table(b, start, end, n, kind, raw, total):
    """已知元素个数 n，反推宽度与表头长；按内容校验，返回 dict 或 None"""
    L = end - start
    if n <= 0 or start < 0 or start >= len(b) or b[start] != 0x0D: return None
    best = None
    for w in (1, 2, 3, 4):
        hb = L - n * w
        if not 3 <= hb <= 8: continue
        s = start + hb
        if s + n * w > len(b): continue
        v = [int.from_bytes(b[s + i * w:s + (i + 1) * w], "little") for i in range(n)]
        if kind == "off":
            if v[0] not in (0, raw): continue
            if any(v[i] >= v[i + 1] for i in range(n - 1)): continue
        else:
            if min(v) <= 0 or raw + sum(v) != total: continue
        score = 2 if b[start + hb - 1] - 0x0C == w else 0
        if best is None or score > best["score"]:
            best = dict(vals=v, w=w, hb=hb, score=score)
    return best


def res_blobs(b, n):
    H = sections(b)
    if not H: return None, "无头部"
    a = read_table(b, H["roff"], H["rsz"], n, "off", H["raw"], len(b))
    c = read_table(b, H["rsz"], H["raw"], n, "sz", H["raw"], len(b))
    if not a or not c: return None, "表反推失败(n=%d)→切割" % n
    offs, sizes = a["vals"], c["vals"]
    base = 0 if offs[0] == H["raw"] else H["raw"]
    if base + offs[-1] + sizes[-1] != len(b): return None, "表尾校验失败→切割"
    out = []
    for o, s in zip(offs, sizes):
        st = base + o
        if s <= 0 or st + s > len(b): return None, "越界→切割"
        out.append(b[st:st + s])
    return out, "表%d/%d" % (a["w"], c["w"])


def carve(b):
    out = []
    for m in SIG.finditer(b):
        s = m.start()
        if b[s:s + 4] == b"RIFF": n = u32(b, s + 4) + 8
        else:
            e = b.find(b"IEND", s)
            if e < 0: continue
            n = e + 8 - s
        if n < 32 or s + n > len(b): continue
        if out and s < out[-1][0] + len(out[-1][1]): continue
        out.append((s, b[s:s + n]))
    return [x for _, x in out]


def real_size(bl):
    if bl[:4] == b"RIFF" and bl[8:12] == b"WEBP":
        i = 12
        while i + 8 <= len(bl):
            cc = bl[i:i + 4]; cs = u32(bl, i + 4); bd = bl[i + 8:i + 8 + cs]
            if cc == b"VP8X" and len(bd) >= 10:
                return (int.from_bytes(bd[4:7], "little") + 1,
                        int.from_bytes(bd[7:10], "little") + 1)
            if cc == b"VP8 ":
                k = bd.find(b"\x9d\x01\x2a")
                return (u16(bd, k + 3) & 0x3FFF, u16(bd, k + 5) & 0x3FFF) if k >= 0 else (0, 0)
            if cc == b"VP8L" and len(bd) >= 5:
                v = int.from_bytes(bd[1:5], "little")
                return (v & 0x3FFF) + 1, ((v >> 14) & 0x3FFF) + 1
            i += 8 + cs + (cs & 1)
        return (0, 0)
    if bl[:8] == b"\x89PNG\r\n\x1a\n" and len(bl) >= 24:
        return int.from_bytes(bl[16:20], "big"), int.from_bytes(bl[20:24], "big")
    try:
        with Image.open(io.BytesIO(bl)) as im: return im.size
    except Exception: return (0, 0)


# ═════════ Python 回退解析 ═════════
class R:
    def __init__(self, b, end, mode):
        self.b, self.end, self.mode = b, end, mode
        self.ok, self.bad = {}, set()

    def cnt(self, p):
        b = self.b
        if p >= len(b): return None
        x = b[p]
        if self.mode == "u8" or x < 0x80: return x, p + 1
        n = 0; q = p
        if self.mode == "leb":
            s = 0
            while q < len(b):
                c = b[q]; q += 1; n |= (c & 0x7F) << s
                if not c & 0x80: return n, q
                s += 7
                if s > 28: return None
            return None
        if self.mode == "be7":
            while q < len(b):
                c = b[q]; q += 1; n = (n << 7) | (c & 0x7F)
                if not c & 0x80: return n, q
                if q - p > 4: return None
            return None
        if self.mode == "tok":
            t = b[p]
            if t == 0x05: return b[p + 1], p + 2
            if t == 0x06: return u16(b, p + 1), p + 3
            return None
        return (u16(b, p), p + 2) if p + 2 <= len(b) else None

    def arr(self, p):
        b = self.b
        if p + 2 > self.end or b[p] != 0x0D: return None
        c = self.cnt(p + 1)
        if not c: return None
        n, q = c
        if q >= self.end or n <= 0: return None
        w = b[q] - 0x0C
        if not 1 <= w <= 4: return None
        s = q + 1; e = s + n * w
        if e > self.end: return None
        return [int.from_bytes(b[s + i * w:s + (i + 1) * w], "little") for i in range(n)], e

    def val(self, p, d=0):
        b = self.b
        if p >= self.end or d > 24: return None
        t = b[p]
        if t == 4: return 0, p + 1
        if t == 5 and p + 2 <= self.end: return b[p + 1], p + 2
        if t == 6 and p + 3 <= self.end: return u16(b, p + 1), p + 3
        if t == 7 and p + 4 <= self.end: return int.from_bytes(b[p + 1:p + 4], "little"), p + 4
        if t == 8 and p + 5 <= self.end: return u32(b, p + 1), p + 5
        if t == 0x15 and p + 2 <= self.end: return ("s", b[p + 1]), p + 2
        if t == 0x16 and p + 3 <= self.end: return ("s", u16(b, p + 1)), p + 3
        if t == 0x19 and p + 2 <= self.end: return ("r", b[p + 1]), p + 2
        if t == 0x1A and p + 3 <= self.end: return ("r", u16(b, p + 1)), p + 3
        if t == 0x0D: return self.arr(p)
        if t in (0x20, 0x21): return self.obj(p, d + 1)
        return None

    def obj(self, p, d=0):
        if p in self.ok: return self.ok[p]
        if p in self.bad: return None
        b = self.b
        if p + 1 >= self.end: self.bad.add(p); return None
        q = p + 1; keys = None
        if b[p] == 0x21:
            ka = self.arr(q)
            if not ka: self.bad.add(p); return None
            keys, q = ka
        n = len(keys) if keys is not None else None
        offs = None; oa = self.arr(q)
        if oa and (n is None or len(oa[0]) == n) and oa[0][0] == 0 and \
           all(oa[0][i] <= oa[0][i + 1] for i in range(len(oa[0]) - 1)):
            offs, q = oa
            if n is None: n = len(offs)
        if not n: self.bad.add(p); return None
        vs = cur = q; vals = []
        for i in range(n):
            r = self.val(vs + offs[i] if offs is not None else cur, d)
            if r is None: self.bad.add(p); return None
            v, cur = r; vals.append(v)
        o = {"keys": keys, "vals": vals, "end": cur}
        self.ok[p] = (o, cur); return o, cur


def py_json(b):
    H = sections(b)
    if not H: return None
    for mode in ("leb", "be7", "tok", "le16", "u8"):
        r = R(b, H["strtab"], mode)
        g = r.obj(H["root"])
        if not g or g[1] != H["strtab"] or g[0]["keys"] is None: continue
        root = g[0]; kv = dict(zip(root["keys"], root["vals"]))
        li = next((i for i, v in enumerate(root["vals"])
                   if isinstance(v, dict) and v["keys"] is None), None)
        ints = sorted(k for k, v in kv.items() if isinstance(v, int))
        if li is None or len(ints) < 2: continue
        L, Hk, Wk = root["keys"][li], ints[0], ints[-1]
        refs = sorted((k, v[1]) for k, v in kv.items()
                      if isinstance(v, tuple) and v[0] == "r")
        if not refs: continue
        sa = read_table(b, H["strtab"], H["strings"], len(refs), "off", 0, len(b))
        if not sa: continue
        strings = []; ok = True
        for o in sa["vals"]:
            p = H["strings"] + o; z = b.find(b"\x00", p, H["roff"])
            if z < 0: ok = False; break
            strings.append(b[p:z].decode("utf-8", "replace"))
        if not ok: continue
        js = {"width": kv[Wk], "height": kv[Hk], "layers": []}
        for d0 in root["vals"][li]["vals"]:
            if not isinstance(d0, dict) or d0["keys"] is None: continue
            k = dict(zip(d0["keys"], d0["vals"]))
            nk = next((kk for kk, vv in k.items()
                       if isinstance(vv, tuple) and vv[0] == "s"), None)
            if nk is None: continue
            si = k[nk][1]
            js["layers"].append(dict(
                layer_id=iv(k.get(Hk + 1)), layer_type=0,
                name=strings[si] if si < len(strings) else "L%d" % si,
                left=iv(k.get(L + 1)), top=iv(k.get(nk + 2)),
                width=iv(k.get(Wk)), height=iv(k.get(Hk)),
                opacity=iv(k.get(nk + 1), 255), type=13, visible=iv(k.get(nk + 4), 1)))
        idk = sorted("%d.tlg" % l["layer_id"] for l in js["layers"])
        if len(idk) == len(refs):
            for (_, ri), k in zip(refs, idk): js[k] = "#resource#%d" % ri
        return js
    return None


# ═════════ 取 JSON / 合成 ═════════
def resmap(js):
    m = {}
    for k, v in js.items():
        if isinstance(v, str) and v.startswith("#resource#"):
            g = re.match(r"^(\d+)", str(k))
            if g:
                try: m[int(g.group(1))] = int(v.rsplit("#", 1)[1])
                except ValueError: pass
    return m


def get_json(f, ctx, log):
    import shlex
    bins, env, opt = ctx["bins"], ctx["env"], ctx["opt"]
    wd = ctx["wd"]
    if opt["engine"] != "python" and bins.get("psb-dump"):
        for tag, src in (("orig", f), ("copy", None)):
            if src is None:
                src = wd / f.name; shutil.copyfile(f, src)
            out = wd / ("d_%s.json" % tag)
            rc, so, se = run([bins["psb-dump"], str(src), str(out)], wd, env)
            txt = out.read_bytes() if out.is_file() else so
            log["dump_" + tag] = dict(rc=rc, bytes=len(txt),
                                      err=se.decode("utf-8", "replace")[:300])
            try:
                j = json.loads(txt.decode("utf-8-sig", "replace"))
                if isinstance(j, dict) and isinstance(j.get("layers"), list) and j["layers"]:
                    log["via"] = "dump/" + tag
                    return norm(j)
            except Exception as e:
                log["dump_" + tag]["json"] = str(e)[:120]
        if opt["engine"] == "rust": return None
    j = py_json(f.read_bytes())
    if j: log["via"] = "py回退"
    return j


def decode(bl):
    try:
        im = Image.open(io.BytesIO(bl)); im.load(); return im.convert("RGBA")
    except Exception:
        with tempfile.TemporaryDirectory(dir=str(CACHE)) as td:
            s = Path(td) / "i.bin"; d = Path(td) / "o.png"; s.write_bytes(bl)
            run(["dwebp", str(s), "-o", str(d), "-quiet"], td, os.environ, 180)
            if d.is_file():
                im = Image.open(d); im.load(); return im.convert("RGBA")
    return None


def put(cv, im, x, y, op):
    if op < 255:
        im = im.copy(); im.putalpha(im.getchannel("A").point(lambda a: a * op // 255))
    W, H = cv.size; w, h = im.size
    sx, sy = max(0, -x), max(0, -y); ex, ey = min(w, W - x), min(h, H - y)
    if ex <= sx or ey <= sy: return
    if (sx, sy, ex, ey) != (0, 0, w, h):
        im = im.crop((sx, sy, ex, ey)); x += sx; y += sy
    cv.alpha_composite(im, (x, y))


def process(f, outdir, ctx):
    opt = ctx["opt"]; stem = f.stem
    if opt["resume"] and ((outdir / (stem + "_base.png")).is_file()
                          or (outdir / (stem + ".png")).is_file()):
        return 0, "· %-22s 跳过" % f.name, False
    ctx = dict(ctx); log = {}
    ctx["wd"] = Path(tempfile.mkdtemp(dir=str(CACHE)))
    try:
        js = get_json(f, ctx, log)
        if not js: raise RuntimeError("JSON 获取失败")
        rm = resmap(js)
        n = (max(rm.values()) + 1) if rm else 0
        b = f.read_bytes()
        blobs, how = (res_blobs(b, n) if n else (None, "无映射→切割"))
        if not blobs or len(blobs) != n: blobs = carve(b)
        W, H = int(js["width"]), int(js["height"])
        ls = [l for l in js["layers"]
              if rm.get(l.get("layer_id")) is not None and rm[l["layer_id"]] < len(blobs)]
        if opt["skip_hidden"]: ls = [l for l in ls if l.get("visible")]
        if not ls: raise RuntimeError("无可用层(映射%d 资源%d)" % (len(rm), len(blobs)))
        dims = [real_size(x) for x in blobs]
        good = sum(1 for l in ls if dims[rm[l["layer_id"]]] == (l["width"], l["height"]))
        warn = good != len(ls)
        full = [l for l in ls if (l["width"], l["height"]) == (W, H)
                and l["left"] == 0 and l["top"] == 0]
        if opt["base"]:
            base = next((l for l in ls if l["name"] == opt["base"]), None); why = "手动"
        elif full:
            v = [l for l in full if l.get("visible")]
            base = (v or full)[-1]; why = "vis" if v else "末层"
        else:
            base = None; why = "无底"
        parts = [l for l in ls if l is not base]
        cache = {}
        def pic(l):
            i = rm[l["layer_id"]]
            if i not in cache: cache[i] = decode(blobs[i])
            return cache[i]
        cv = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        if base is not None:
            im = pic(base)
            if im: put(cv, im, base["left"], base["top"], base.get("opacity", 255))
        outdir.mkdir(parents=True, exist_ok=True)
        used = set(); cnt = 0; crop = 0
        def save(img, tag):
            nonlocal cnt
            nm = tag; k = 2
            while nm in used: nm = "%s_%d" % (tag, k); k += 1
            used.add(nm)
            p = outdir / (stem + "_" + nm + ".png"); t = p.with_suffix(".tmp")
            img.save(t, format="PNG", compress_level=opt["compress"])
            os.replace(t, p); cnt += 1
        if not parts:
            p = outdir / (stem + ".png"); t = p.with_suffix(".tmp")
            cv.save(t, format="PNG", compress_level=opt["compress"])
            os.replace(t, p); cnt = 1
        else:
            save(cv, "base")
            for l in parts:
                if STOP: break
                im = pic(l)
                if im is None: continue
                tw, th = l["width"], l["height"]
                if im.size != (tw, th):
                    if im.size == (tw, th * 2): im = im.crop((0, 0, tw, th)); crop += 1
                    elif im.size == (tw * 2, th): im = im.crop((0, 0, tw, th)); crop += 1
                    elif im.size[0] >= tw and im.size[1] >= th:
                        im = im.crop((0, 0, tw, th)); crop += 1
                c = cv.copy(); put(c, im, l["left"], l["top"], l.get("opacity", 255))
                save(c, l["name"]); del c
                cache.pop(rm[l["layer_id"]], None)
        if opt["json_out"]:
            Path(opt["json_out"]).mkdir(parents=True, exist_ok=True)
            (Path(opt["json_out"]) / (stem + ".json")).write_text(
                json.dumps(js, ensure_ascii=False), "utf-8")
        return cnt, "✓ %-22s %dx%d base=%s(%s) +%d [%s|%s]%s%s" % (
            f.name, W, H, base["name"] if base else "无", why, len(parts),
            log.get("via", "?"), how,
            " ⚠校验%d/%d" % (good, len(ls)) if warn else "",
            " 裁%d" % crop if crop else ""), warn
    finally:
        shutil.rmtree(ctx["wd"], ignore_errors=True)


def _init_worker():
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    signal.signal(signal.SIGTERM, signal.SIG_DFL)


def worker(t):
    f, out, ctx = t
    try:
        return process(Path(f), Path(out), ctx)
    except Exception as e:
        return 0, "✗ %-22s %s: %s" % (Path(f).name, type(e).__name__, e), True


# ═════════ CLI ═════════
def is_pimg(p):
    try:
        with p.open("rb") as fh: return fh.read(4) == b"PSB\0"
    except Exception: return False


def collect(pats):
    out = []
    def walk(d):
        for x in sorted(d.rglob("*")):
            if x.is_file() and is_pimg(x): out.append(x.resolve())
    for pat in pats:
        p = Path(pat)
        if p.is_dir(): walk(p)
        elif p.is_file():
            if is_pimg(p): out.append(p.resolve())
        else:
            for m in sorted(glob.glob(pat, recursive=True)):
                q = Path(m)
                if q.is_dir(): walk(q)
                elif q.is_file() and is_pimg(q): out.append(q.resolve())
    seen = set(); r = []
    for x in out:
        if x not in seen: seen.add(x); r.append(x)
    return r


def bar(d, t, cur, w=24):
    f = int(w * d / max(t, 1))
    return "\r[%s%s] %d/%d (%5.1f%%) %-22s" % ("#" * f, "-" * (w - f), d, t,
                                               100.0 * d / max(t, 1), cur[:22])


def selftest(bins, env):
    print("pimg-merge", __version__)
    print("Python", sys.version.split()[0], "| Pillow", Image.__version__,
          "| WebP:", features.check("webp"))
    print("二进制目录:", Path(next(iter(bins.values()))).parent if bins else "未找到")
    if "psb-dump" in bins:
        rc, so, se = run([bins["psb-dump"]], CACHE, env, 20)
        print("psb-dump → rc=%d %s" % (rc, (so + se).decode("utf-8", "replace").strip()[:120]))
    print("缓存:", CACHE, "可执行:", os.access(CACHE, os.X_OK))
    if not features.check("webp"): print("提示: pkg install libwebp （dwebp 兜底）")


def why(f, ctx):
    print("文件: %s  %d 字节" % (f, f.stat().st_size))
    b = f.read_bytes(); print("头部段:", sections(b))
    ctx = dict(ctx); log = {}; ctx["wd"] = Path(tempfile.mkdtemp(dir=str(CACHE)))
    try:
        js = get_json(f, ctx, log)
        for k, v in log.items():
            if k.startswith("dump_"): print(" ", k, v)
        print(" via =", log.get("via"))
        if not js: print("!! JSON 失败"); return
        rm = resmap(js); n = max(rm.values()) + 1 if rm else 0
        blobs, how = res_blobs(b, n)
        if not blobs: blobs = carve(b); how += "→切割"
        print("资源: %s 数量=%d, layers=%d" % (how, len(blobs), len(js["layers"])))
        bad = [(l["name"], (l["width"], l["height"]), real_size(blobs[rm[l["layer_id"]]]))
               for l in js["layers"] if rm.get(l["layer_id"]) is not None
               and rm[l["layer_id"]] < len(blobs)
               and real_size(blobs[rm[l["layer_id"]]]) != (l["width"], l["height"])]
        print("尺寸不符 %d 项: %s" % (len(bad), bad[:8]))
    finally:
        shutil.rmtree(ctx["wd"], ignore_errors=True)


def main():
    global STOP
    ap = argparse.ArgumentParser(description="PIMG/PSB 分层 CG 批量合并 v" + __version__,
        usage="python pimg_merge.py <目标目录|文件|*> [输出目录] [-j 8]")
    ap.add_argument("paths", nargs="*")
    ap.add_argument("-j", "--jobs", type=int, default=min(8, os.cpu_count() or 4))
    ap.add_argument("-c", "--compress", type=int, default=1)
    ap.add_argument("--bin-dir")
    ap.add_argument("--engine", choices=["auto", "rust", "python"], default="auto")
    ap.add_argument("--layout", choices=["auto", "flat", "mirror"], default="auto")
    ap.add_argument("--json-out"); ap.add_argument("--base")
    ap.add_argument("--skip-hidden", action="store_true")
    ap.add_argument("--resume", action="store_true")
    ap.add_argument("--why", action="store_true")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--version", action="version", version="pimg-merge " + __version__)
    a = ap.parse_args()
    CACHE.mkdir(parents=True, exist_ok=True)
    bins, env = resolve_bins(a.bin_dir)
    if a.selftest: selftest(bins, env); return
    opt = dict(engine=a.engine, compress=max(0, min(9, a.compress)), base=a.base,
               skip_hidden=a.skip_hidden, resume=a.resume, json_out=a.json_out)
    ctx = dict(bins=bins, env=env, opt=opt)
    if a.why:
        for f in collect(a.paths): why(f, ctx); print("=" * 60)
        return
    if len(a.paths) < 2: ap.error("最后一个是输出目录")
    *inp, o = a.paths
    outdir = Path(o).resolve()
    fs = collect(inp)
    if not fs: sys.exit("没找到 PIMG/PSB 文件")
    common = Path(os.path.commonpath([str(f.parent) for f in fs]))
    dup = any(c > 1 for c in Counter(f.stem for f in fs).values())
    mirror = a.layout == "mirror" or (a.layout == "auto" and dup)
    if mirror: print("重名/镜像模式 → 输出保留子目录结构", flush=True)
    outdir.mkdir(parents=True, exist_ok=True)
    tasks = [(str(f), str(outdir / f.relative_to(common).parent if mirror else outdir), ctx)
             for f in fs]
    total = len(fs); done = tot = ok = 0; warns = []; t0 = time.time()
    print("v%s | psb-dump 绝对路径 | 资源=偏移表 | %d 进程 | %d 文件"
          % (__version__, a.jobs, total), flush=True)

    def tick(res, name):
        nonlocal done, tot, ok
        n, line, w = res
        done += 1; tot += n; ok += 1 if n else 0
        if w: warns.append(name)
        sys.stdout.write("\r" + " " * 100 + "\r"); print(line)
        sys.stdout.write(bar(done, total, name)); sys.stdout.flush()

    def onint(s, f):
        global STOP; STOP = True

    signal.signal(signal.SIGINT, onint)

    if a.jobs <= 1:
        for t in tasks:
            if STOP: break
            tick(worker(t), Path(t[0]).name)
    else:
        import multiprocessing as mp
        from concurrent.futures import ProcessPoolExecutor, wait, FIRST_COMPLETED
        try: c = mp.get_context("fork")
        except ValueError: c = mp.get_context()
        ex = ProcessPoolExecutor(max_workers=a.jobs, mp_context=c, initializer=_init_worker)
        pending = set(); futs = {}
        try:
            for t in tasks: futs[ex.submit(worker, t)] = t
            _CHILDREN[:] = list(getattr(ex, "_processes", None) or {})
            pending = set(futs)
            while pending and not STOP:
                d, pending = wait(pending, timeout=0.25, return_when=FIRST_COMPLETED)
                for fu in d:
                    try: res = fu.result()
                    except Exception as e: res = (0, "✗ " + str(e)[:70], True)
                    tick(res, Path(futs[fu][0]).name)
        finally:
            if STOP:
                for fu in pending:
                    try: fu.cancel()
                    except Exception: pass
                try: ex.shutdown(wait=False, cancel_futures=True)
                except Exception: pass
                ps = _CHILDREN or list(getattr(ex, "_processes", None) or {})
                for p in ps:
                    try:
                        if p.is_alive(): p.terminate()
                    except Exception: pass
                for p in ps:
                    try:
                        p.join(1.0)
                        if p.is_alive(): p.kill()
                    except Exception: pass
            else:
                try: ex.shutdown(wait=True)
                except Exception: pass

    sys.stdout.write("\r" + " " * 100 + "\r")
    if STOP:
        print("已中断: %d/%d 文件, %d 张 PNG → %s" % (done, total, tot, outdir))
        if warns: print("需复查(%d): %s" % (len(warns), ", ".join(warns[:20])))
        sys.stdout.flush(); sys.stderr.flush()
        os._exit(130)
    print("—— %d/%d 文件, %d 张 PNG, %.1fs → %s" % (ok, total, tot, time.time() - t0, outdir))
    if warns: print("需复查(%d): %s" % (len(warns), ", ".join(warns[:20])))


if __name__ == "__main__":
    main()
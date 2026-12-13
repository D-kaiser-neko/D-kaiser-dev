# D-kaiser-dev

D-kaiser 的个人开发仓库，汇集音乐服务、文件同步、Termux 工具以及图像处理等实验项目。

## 项目概览

| 模块 | 类型 | 说明 |
| --- | --- | --- |
| [`D-kaiser-music`](./D-kaiser-music) | Python / Web | 本地音乐服务与 Web 控制台 |
| [`foldersync_pro`](./foldersync_pro) | Shell / JSON | 面向 Termux 的文件同步与管理工具 |
| [`D-kaiser_tools`](./D-kaiser_tools) | Shell | Termux 初始化、无线调试及终端菜单工具 |
| [`[重构]krkr合并.pimg差分图`](./%5B%E9%87%8D%E6%9E%84%5Dkrkr%E5%90%88%E5%B9%B6.pimg%E5%B7%AE%E5%88%86%E5%9B%BE) | Rust / Python | krkr PIMG 差分图合并与语音转换工具 |
| [`bin开发`](./bin%E5%BC%80%E5%8F%91) | Shell / 可执行工具 | 二进制及命令行相关开发内容 |
| [`other`](./other) | 混合 | 其他零散实验代码 |
| [`有意思项目`](./%E6%9C%89%E6%84%8F%E6%80%9D%E9%A1%B9%E7%9B%AE) | 混合 | 有趣或待整理的项目集合 |

## 主要模块

### D-kaiser-music

基于 Python 的音乐 Web 控制台，提供本地 HTTP 服务入口。

主要文件：

- `main.py`：启动 HTTP 服务，默认监听 `0.0.0.0:8888`
- `config.py`：端口、请求头及音乐搜索配置
- `core/`：核心业务与 API 处理逻辑
- `server/`：HTTP 请求处理
- `static/`：前端静态资源

运行：

```bash
cd D-kaiser-music
pip install -r requirements.txt
python main.py
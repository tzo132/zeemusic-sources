# ZeeMusic Sources

ZeeMusic 车机音乐播放器专属云端音源仓库（GitHub Actions 每日两次自动进货补源、测活优选、去重镜像）。

## 订阅地址（ZeeMusic 已默认预绑定）

- 仓库地址：`https://github.com/tzo132/zeemusic-sources/blob/main/sources.json`
- 国内 CDN 加速直链：`https://fastly.jsdelivr.net/gh/tzo132/zeemusic-sources@main/sources.json`

## 自动维护机制

- 每天北京时间 `10:00` 与 `22:00` 自动运行 `scripts/probe_music_sources.py`。
- 自动拉取全平台实测状态矩阵（覆盖 QQ `tx`、网易云 `wy`、酷我 `kw`、酷狗 `kg`、咪咕 `mg`、汽水 `qs`），按全平台可用性、历史稳定率与延迟优选前 6 个洛雪 v2.0 `.js` 音源。
- 所有验证通过的 `.js` 音源自动镜像到本仓库 `sources/` 目录下，客户端通过国内多节点 CDN 直接拉取，不依赖第三方外链站点。

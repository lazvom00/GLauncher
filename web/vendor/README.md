# Vendored third-party code

Nothing in here is loaded from the network at runtime. The launcher page has
access to `window.pywebview.api`, so it never executes remotely-hosted
scripts - libraries it needs are copied in here, pinned, and checked by
`tests/test_vendor.py` (which fails if a file's SHA-256 changes).

| File | What | Version | License |
|------|------|---------|---------|
| `skinview3d.bundle.js` | 3D Minecraft skin viewer (bundles three.js) used by the Skins page | 3.4.2 | MIT (`skinview3d.LICENSE`) |

Source: `npm pack skinview3d@3.4.2` -> `bundles/skinview3d.bundle.js`
(SHA-256 `e2a60ce607f2169e24b18bfd6e5214113b66f30d92e23f9a021ebbd4b21c08d3`).
Reviewed: contains no fetch/XMLHttpRequest/WebSocket/eval/Function use.

To update: download the new version the same way, review it, copy it here,
and update the version and hash above and in `tests/test_vendor.py`.

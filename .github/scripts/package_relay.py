"""打包 Linux 中继服务：白名单源码与文档，不导入、不运行服务。

用法：
    python -B .github/scripts/package_relay.py --tag v0.1.5

输出 .XMTEMP/linux-relay/dist/XM-IMS-<version>-linux-relay.zip，仅含 relay/ 下的
四个 Python 文件与两份文档；不打包 Key、证书私钥、缓存、运行数据或业务代码。
"""

import argparse
import sys
import zipfile
from pathlib import Path

import release

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
RELAY_DIR = PROJECT_ROOT / "relay"
DIST_DIR = PROJECT_ROOT / ".XMTEMP" / "linux-relay" / "dist"

# 白名单：保持 relay/ 目录结构，不递归拷贝整个仓库
RELAY_FILES = ("main.py", "server.py", "session.py", "protocol.py",
               "README.md", "PROTOCOL.md")


def fail(message):
    print(f"中继打包失败：{message}", file=sys.stderr)
    raise SystemExit(1)


def build(tag, output_dir=None):
    version = release.check_tag_version(tag)
    name = release.relay_asset_name(version)
    missing = [item for item in RELAY_FILES if not (RELAY_DIR / item).is_file()]
    if missing:
        fail("缺少中继源码或文档：" + "、".join(missing))

    target_dir = Path(output_dir) if output_dir else DIST_DIR
    target_dir.mkdir(parents=True, exist_ok=True)
    output = target_dir / name
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        for item in RELAY_FILES:
            archive.write(RELAY_DIR / item, f"relay/{item}")
    print(f"中继包：{output}（{output.stat().st_size / 1024:.1f} KB）")
    return output


def main(argv=None):
    parser = argparse.ArgumentParser(description="打包 XM-IMS Linux 中继服务")
    parser.add_argument("--tag", required=True, help="版本 tag，vX.Y.Z 或 X.Y.Z")
    parser.add_argument("--output-dir", help="输出目录，默认 .XMTEMP/linux-relay/dist")
    args = parser.parse_args(argv)
    build(args.tag, args.output_dir)
    return 0


if __name__ == "__main__":
    sys.exit(main())

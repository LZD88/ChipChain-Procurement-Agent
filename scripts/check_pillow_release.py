"""Gate the scheduled Pillow recheck on a non-yanked stable PyPI release."""
from importlib.metadata import version
import json
import os
import re
import sys
from urllib.request import urlopen


def fixed_release(value: str) -> bool:
    match = re.fullmatch(r"([0-9]+)\.([0-9]+)\.([0-9]+)(?:\.post[0-9]+)?", value)
    return bool(match and tuple(map(int, match.groups())) >= (13, 1, 0))


def report(message: str) -> None:
    print(message)
    if summary := os.getenv("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as stream:
            print(message, file=stream)


def main() -> None:
    if sys.argv[1:] == ["--installed"]:
        actual = version("pillow")
        report(f"实际安装的 Pillow 版本为 {actual}。")
        if not fixed_release(actual):
            raise SystemExit("依赖解析未选中 Pillow 13.1.0 或更高正式版。")
        return

    with urlopen("https://pypi.org/pypi/pillow/json", timeout=15) as response:
        releases = json.load(response)["releases"]
    if not releases:
        raise ValueError("PyPI 未返回 Pillow 发布记录。")
    ready = any(fixed_release(v) and any(not f["yanked"] for f in files)
                for v, files in releases.items())
    if output := os.getenv("GITHUB_OUTPUT"):
        with open(output, "a", encoding="utf-8") as stream:
            print(f"ready={str(ready).lower()}", file=stream)
    report("Pillow 修复正式版已发布，进入依赖复验。" if ready else
           "PyPI 暂无可用的 Pillow 13.1.0 或更高正式版。本次只检查发布状态，未执行审计。")


if __name__ == "__main__":
    main()

"""Run with Python or package with PyInstaller --onefile --paths core."""
import json
from pathlib import Path
import sys
import time
import uuid

if not getattr(sys, 'frozen', False):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'core'))
import network_check


def main():
    quiet = '--quiet' in sys.argv
    if sys.stdout:
        sys.stdout.reconfigure(errors='replace')
    print('Studio 网络检测 · 登录服务和阿珂各直连 3 次，约需 3 至 30 秒。')
    print('不登录、不携带 Key、不提交生产任务。检测报告只保存在本机。')
    targets = {'login': network_check.LOGIN, 'ake': network_check.AKE}
    stamp = time.strftime('%Y%m%d-%H%M%S')
    results = network_check.run(targets)
    body = {'format': 1, 'local_time': stamp, 'mode': 'direct', 'results': results}
    for name, rows in results.items():
        print('登录服务' if name == 'login' else '阿珂', '收到 HTTP 响应', sum('status' in r for r in rows), '/ 3')
        for row in rows:
            print('  ', row.get('family', ''), row['stage'], row.get('status') or row.get('error'), row['ms'], '毫秒')
    print('匿名检测出现 401 或 403 说明收到了响应，无法据此判断 Key 或生成任务是否正常。')
    folder = Path(sys.executable if getattr(sys, 'frozen', False) else __file__).resolve().parent
    filename = f'Studio-network-{stamp}-{uuid.uuid4().hex[:6]}.json'
    for directory in (folder, Path.home() / 'Downloads'):
        try:
            with (directory / filename).open('x', encoding='utf-8') as out:
                json.dump(body, out, indent=2)
        except OSError:
            continue
        print('请将检测文件交给管理员。文件位置为', directory / filename)
        break
    else:
        print('写入失败，请将工具移到可写文件夹后重试。')
    if not quiet:
        try:
            input('按回车关闭窗口')
        except EOFError:
            pass


if __name__ == '__main__':
    main()

import argparse
import json
import os
import sys
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .zenmoney import ZenMoneyError, describe_tools


def main() -> None:
    os.umask(0o077)
    parser = argparse.ArgumentParser(prog='tbank-stats')
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('check', help='Проверить токен и показать схемы инструментов Дзен-мани')
    serve_cmd = commands.add_parser('serve', help='Запуск MCP через stdio (только чтение)')
    serve_cmd.add_argument('--timezone', default='Europe/Moscow')
    serve_cmd.add_argument('--plan', type=Path,
                           default=Path.home() / '.openbot-tbank-stats' / 'plan.json')
    args = parser.parse_args()
    if args.command == 'check':
        try:
            print(json.dumps(describe_tools(), ensure_ascii=False, indent=2))
        except ZenMoneyError as error:
            sys.exit(str(error))
        return
    from .server import serve

    try:
        tz = ZoneInfo(args.timezone)
    except (ZoneInfoNotFoundError, ValueError):
        parser.error('Укажите часовой пояс IANA, например Europe/Moscow.')
    serve(tz, args.plan.expanduser())


if __name__ == '__main__':
    main()

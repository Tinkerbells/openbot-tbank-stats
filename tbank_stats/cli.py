import argparse
import json
import os
import sqlite3
import sys
from datetime import date
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .ledger import import_statement
from .statement import StatementError


def main() -> None:
    os.umask(0o077)
    parser = argparse.ArgumentParser(prog='tbank-stats')
    parser.add_argument('--db', type=Path, default=Path.home() / '.openbot-tbank-stats' / 'ledger.sqlite3')
    commands = parser.add_subparsers(dest='command', required=True)
    import_cmd = commands.add_parser('import', help='Импорт CSV из личного кабинета Т-Банка')
    import_cmd.add_argument('csv', type=Path)
    import_cmd.add_argument('--since', type=date.fromisoformat,
                            help='Начало полной выгрузки (ГГГГ-ММ-ДД)')
    import_cmd.add_argument('--through', type=date.fromisoformat,
                            help='Конец полной выгрузки (ГГГГ-ММ-ДД)')
    serve_cmd = commands.add_parser('serve', help='Запуск MCP через stdio (только чтение)')
    serve_cmd.add_argument('--timezone', default='Europe/Moscow')
    serve_cmd.add_argument('--plan', type=Path, help='Локальный JSON с бюджетом и кредиткой')
    args = parser.parse_args()
    db = args.db.expanduser()
    if args.command == 'import':
        try:
            result = import_statement(db, args.csv, args.since, args.through)
        except StatementError as error:
            sys.exit(str(error))
        except (OSError, sqlite3.Error):
            sys.exit('Не удалось прочитать CSV или записать базу. Проверьте путь и права доступа.')
        print(json.dumps(result, ensure_ascii=False))
    else:
        from .server import serve

        try:
            tz = ZoneInfo(args.timezone)
        except (ZoneInfoNotFoundError, ValueError):
            parser.error('Укажите часовой пояс IANA, например Europe/Moscow.')
        serve(db, tz, (args.plan or db.with_name('plan.json')).expanduser())


if __name__ == '__main__':
    main()

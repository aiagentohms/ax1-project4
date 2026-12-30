"""Windows Docker Desktop 전용 Langfuse 관리. 회의 실행기와 분리한다."""
import argparse
import json
import os
from pathlib import Path
import secrets
import subprocess
import time
from http.client import HTTPConnection, HTTPException

COMPOSE = Path(__file__).resolve().parents[2] / 'compose.langfuse.yaml'
KEYS = ('POSTGRES_PASSWORD', 'CLICKHOUSE_PASSWORD', 'MINIO_ROOT_PASSWORD',
        'REDIS_AUTH', 'NEXTAUTH_SECRET', 'SALT', 'ENCRYPTION_KEY')


def initialize(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with path.open('x', encoding='ascii', newline='\n') as stream:
            for key in KEYS:
                stream.write(f'{key}={secrets.token_hex(32)}\n')
    except FileExistsError:
        if not path.is_file():
            raise


def healthy() -> bool:
    # https://langfuse.com/self-hosting/configuration/health-readiness
    connection = HTTPConnection('127.0.0.1', 3000, timeout=2)
    try:
        connection.request('GET', '/api/public/health')
        response = connection.getresponse()
        if response.status != 200:
            return False
        data = json.loads(response.read(4096))
        return isinstance(data, dict) and data.get('status') == 'OK'
    except (OSError, ValueError, HTTPException):
        return False
    finally:
        connection.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['up', 'status', 'stop'])
    action = parser.parse_args().action
    path = Path(os.environ['LOCALAPPDATA']) / 'JeonggiLangfuse' / '.env'
    allowed = {'PATH', 'SYSTEMROOT', 'COMSPEC', 'LOCALAPPDATA', 'APPDATA',
               'USERPROFILE', 'TEMP', 'TMP', 'PROGRAMDATA', 'PATHEXT', 'WINDIR', 'PROGRAMFILES'}
    env = {k: v for k, v in os.environ.items() if k.upper() in allowed}
    # https://docs.docker.com/reference/cli/docker/compose/up/
    command = ['docker', '--context', 'desktop-linux', 'compose', '-p', 'jeonggi-langfuse',
               '--env-file', str(path), '-f', str(COMPOSE)]

    def compose(*args: str) -> str:
        result = subprocess.run([*command, *args], env=env, check=True, timeout=240,
                                cwd=path.parent, capture_output=True)
        return result.stdout.decode('utf-8', errors='replace').strip()

    try:
        if action == 'up':
            initialize(path)
        if not path.is_file():
            print('로컬 설정 없음')
            return 1
        compose('config', '-q')
        if action == 'stop':
            compose('stop')
            return int(bool(compose('ps', '--status', 'running', '--services')))
        if action == 'up':
            compose('up', '-d', '--wait', '--wait-timeout', '150')
        required = set(compose('config', '--services').splitlines())
        for attempt in range(46 if action == 'up' else 1):
            if attempt:
                time.sleep(2)
            if healthy() and required and required == set(compose('ps', '--status', 'running', '--services').splitlines()):
                print('Langfuse 준비 완료 http://127.0.0.1:3000')
                return 0
        print('Langfuse 준비 미완료')
    except (OSError, subprocess.SubprocessError) as error:
        print('로컬 설정 또는 Docker Desktop 확인 필요:', type(error).__name__)
    return 1


if __name__ == '__main__':
    raise SystemExit(main())

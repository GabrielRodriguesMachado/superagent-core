import re
import sys
from pathlib import Path
from textwrap import indent


def main():
    if len(sys.argv) != 2 or re.fullmatch(r'[0-9a-fA-F]{40}', sys.argv[1]) is None:
        print('Informe um SHA com exatamente 40 caracteres hexadecimais.', file=sys.stderr)
        return 1

    sha = sys.argv[1]
    deploy = Path(__file__).resolve().parent
    compose = (deploy / 'compose.yml').read_text()
    compose = compose.replace('.git#main\n', f'.git#{sha}\n').replace('${SUPERAGENT_COMMIT:-}', sha)
    for name in ('start.sh', 'bb-shim.sh'):
        script = (deploy / name).read_text().replace('$', '$$')
        compose = compose.replace(f'    file: ./{name}\n', '    content: |\n' + indent(script, '      '))
    sys.stdout.write(compose)
    return 0


if __name__ == '__main__':
    sys.exit(main())

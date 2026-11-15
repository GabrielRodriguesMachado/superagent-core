from pathlib import Path

README = Path(__file__).resolve().parents[1] / 'README.md'


def test_readme_stays_short():
    assert len(README.read_text().splitlines()) <= 150

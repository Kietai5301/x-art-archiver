from pathlib import Path

from setuptools import setup


requirements = Path(__file__).with_name("requirements.txt").read_text(encoding="utf-8")
twscrape_pin, = (line for line in requirements.splitlines() if line.startswith("twscrape=="))
setup(version=twscrape_pin.removeprefix("twscrape=="))

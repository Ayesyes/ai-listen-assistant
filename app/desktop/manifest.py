"""Build-time only. Emit the fixed download allowlist. No local environment is copied."""
from pathlib import Path
import hashlib, json, re, sys
from urllib.parse import unquote, urlsplit

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from install_model import FILES, REPO, REVISION
from ai_reader.paths import TTS_MODEL_NAME

def manifest():
    python = {
        "filename": "python.tar.gz",
        "url": "https://releases.astral.sh/github/python-build-standalone/releases/download/20261003/cpython-3.11.17%2B20261003-aarch64-apple-darwin-install_only_stripped.tar.gz",
        "sha256": "0c9fbd0b2ddfbb6877493a650259bf379ee71a91b17f0f5f06dd2dcd52fbcade",
        "size": 26974674,
    }
    wheels = json.loads((HERE / 'wheels.json').read_text())
    def norm(name):
        return re.sub(r'[-_.]+', '-', name.lower())
    pins = {norm(line.split("==")[0]):line.split("==")[1] for line in
            (HERE.parent / "requirements.lock.txt").read_text().splitlines() if "==" in line}
    assert len(pins) == len(wheels)
    for entry in wheels:
        file = entry['filename']
        name, version, *_ = file.split('-')
        assert pins.pop(norm(name)) == version
        assert re.fullmatch(r'[A-Za-z0-9_.+-]+\.whl',file)
        assert entry["url"].startswith("https://files.pythonhosted.org/packages/")
        assert unquote(urlsplit(entry["url"]).path).endswith("/"+file)
        assert re.fullmatch("[a-f0-9]{64}", entry["sha256"]) and entry['size'] > 0
    model = [dict(filename=name, url=f"https://huggingface.co/{REPO}/resolve/{REVISION}/{name}",
                  size=size, sha256=sha) for name,(size,sha) in FILES.items()]
    tag = hashlib.sha256(json.dumps([python,wheels],sort_keys=True).encode()).hexdigest()[:16]
    return dict(engine="desktop-"+tag, python=python, wheels=wheels, model=model,
                modelName=TTS_MODEL_NAME, revision=REVISION)

if __name__=="__main__":
    print(json.dumps(manifest(),sort_keys=True,indent=2))

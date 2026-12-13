"""Download the pinned public TTS model into this user's application data."""
from __future__ import annotations

import fcntl
import hashlib
import sys
from pathlib import Path

from ai_reader import paths

REPO = "mlx-community/Qwen3-TTS-12Hz-0.6B-CustomVoice-8bit"
REVISION = "049ef77fe8816b536193c0c25f9a214d17921282"

# Size in bytes and SHA-256 of each required file in the pinned upstream revision.
FILES = {
    "config.json": (6058, "2eea3665564268139c3beb8d497fd3c2e4524e9eed5452836cdf1de96ed3cdbd"),
    "generation_config.json": (245, "f1b90b4513f3b34c62851049e2492d7b4c5940daf1276f89c82b8ef04127f3aa"),
    "merges.txt": (1671839, "599bab54075088774b1733fde865d5bd747cbcc7a547c5bc12610e874e26f5e3"),
    "model.safetensors": (1286743170, "3bcb2c4a127e6243e81a30b7126c7865f686d3559de4f938e5d3b150c6a9560d"),
    "model.safetensors.index.json": (71447, "0c92041960fa189cf35ae538c8d9ca07c468edddd0c9bb52274c5d4d287a860b"),
    "preprocessor_config.json": (127, "efdde1022ea9d76928bf7a9cd53139138f5ba2e466e837f08f6105ab1af1c119"),
    "speech_tokenizer/config.json": (2336, "ee65bb901c876664ab8707c487157aa1a6ee57c65969b28fb5ec9dc211e68167"),
    "speech_tokenizer/configuration.json": (76, "6bc26d64eb5024b4d1dab5a52371958b429256d6c9d59787f1f5294a54e0cebd"),
    "speech_tokenizer/model.safetensors": (682293092, "836b7b357f5ea43e889936a3709af68dfe3751881acefe4ecf0dbd30ba571258"),
    "speech_tokenizer/preprocessor_config.json": (234, "fcb3805e597e786d4067706e602f6688524640f8d3396790e2e09b5942fcbdfb"),
    "tokenizer_config.json": (7344, "dc3c31c3bdaedd5016382bb3cbe07323026775ad51f5a4fb564505992ae4a670"),
    "vocab.json": (2776833, "ca10d7e9fb3ed18575dd1e277a2579c16d108e32f27439684afa0e10b1440910"),
}


def bad_files(folder: Path) -> list[str]:
    failures = []
    for name, (size, digest) in FILES.items():
        path = folder / name
        if path.is_file() and not path.is_symlink() and path.stat().st_size == size:
            with path.open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() == digest:
                    continue
        failures.append(name)
    return failures


def install() -> Path:
    from huggingface_hub import snapshot_download

    dest = paths.installed_tts_model()
    paths.ensure_dir(paths.assert_outside_workspace(dest.parent))
    stage = dest.with_name(f".{dest.name}.download")
    lock = dest.with_name(f".{dest.name}.lock")
    with lock.open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        if dest.exists() or dest.is_symlink():
            if dest.is_symlink() or bad_files(dest):
                raise ValueError(f"现有模型文件校验未通过，请先移开目录：{dest}")
            return dest
        if stage.is_symlink():
            raise ValueError(f"下载目录不能是符号链接：{stage}")
        print("正在获取本地语音模型，约 2 GB。可在下载中断后重试。", flush=True)
        snapshot_download(
            REPO, revision=REVISION, endpoint="https://huggingface.co",
            local_dir=stage, allow_patterns=list(FILES), token=False,
        )
        failures = bad_files(stage)
        if failures:
            # Clear only files we downloaded. A later retry can reuse valid files.
            for name in failures:
                (stage / name).unlink(missing_ok=True)
            raise ValueError("模型文件校验失败，请重试：" + "、".join(failures))
        stage.rename(dest)
        return dest


if __name__ == "__main__":
    try:
        print(f"本地语音模型校验通过：{install()}")
    except (OSError, RuntimeError, ValueError) as error:
        sys.exit(str(error))

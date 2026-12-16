#!/usr/bin/env python3
"""Інтерактивне завантаження відео з YouTube: посилання -> якість -> папка (як у браузері)."""

import json
import os
import re
import shutil
import subprocess
import sys

ZENITY_ICON = "video-x-generic"


def check_deps():
    missing = [tool for tool in ("yt-dlp", "zenity", "ffmpeg") if shutil.which(tool) is None]
    if missing:
        zenity_error(
            "Не знайдено потрібні програми: " + ", ".join(missing) +
            "\nВстанови їх, напр.: sudo pacman -S " + " ".join(missing)
        )
        sys.exit(1)


def zenity_error(text):
    subprocess.run(["zenity", "--error", "--title=Помилка", f"--text={text}", "--width=400"])


def zenity_info(text):
    subprocess.run(["zenity", "--info", "--title=Готово", f"--text={text}", "--width=400"])


def ask_url():
    result = subprocess.run(
        [
            "zenity", "--entry",
            "--title=Завантаження відео з YouTube",
            "--text=Встав посилання на відео:",
            "--width=450",
        ],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        sys.exit(0)
    url = result.stdout.strip()
    if not url:
        zenity_error("Посилання не може бути порожнім.")
        sys.exit(1)
    return url


def fetch_info(url):
    proc = subprocess.Popen(
        ["yt-dlp", "-j", "--no-playlist", url],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    progress = subprocess.Popen(
        [
            "zenity", "--progress", "--pulsate", "--no-cancel",
            "--title=Завантаження відео з YouTube",
            "--text=Отримую інформацію про відео...",
            "--width=350", "--auto-close",
        ],
        stdin=subprocess.PIPE, text=True,
    )
    out, err = proc.communicate()
    progress.stdin.write("100\n")
    progress.stdin.close()
    progress.wait()

    if proc.returncode != 0:
        zenity_error("Не вдалося отримати дані про відео.\n\n" + err.strip()[-800:])
        sys.exit(1)
    try:
        return json.loads(out)
    except json.JSONDecodeError:
        zenity_error("Не вдалося розпізнати відповідь yt-dlp.")
        sys.exit(1)


def build_quality_options(info):
    heights = sorted(
        {f["height"] for f in info.get("formats", [])
         if f.get("height") and f.get("vcodec") not in (None, "none")},
        reverse=True,
    )

    options = []
    options.append(("TRUE", "auto", "Найкраща якість (авто)", "bv*+ba/b"))
    for h in heights:
        options.append(("FALSE", str(h), f"{h}p", f"bv*[height<={h}]+ba/b[height<={h}]"))
    options.append(("FALSE", "audio", "Тільки аудіо (MP3)", "ba/b"))
    return options


def ask_quality(options):
    rows = []
    for selected, key, label, _selector in options:
        rows.extend([selected, label])

    result = subprocess.run(
        [
            "zenity", "--list", "--radiolist",
            "--title=Завантаження відео з YouTube",
            "--text=Обери якість:",
            "--column=", "--column=Якість",
            "--width=350", "--height=400",
            *rows,
        ],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        sys.exit(0)
    chosen_label = result.stdout.strip()
    for selected, key, label, selector in options:
        if label == chosen_label:
            return key, selector
    sys.exit(0)


def ask_folder():
    default_dir = os.path.join(os.path.expanduser("~"), "Downloads")
    if not os.path.isdir(default_dir):
        default_dir = os.path.expanduser("~")

    result = subprocess.run(
        [
            "zenity", "--file-selection", "--directory",
            "--title=Обери папку для збереження",
            f"--filename={default_dir}/",
        ],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        sys.exit(0)
    return result.stdout.strip()


def download(url, quality_key, selector, folder, title):
    out_template = os.path.join(folder, "%(title)s.%(ext)s")
    cmd = ["yt-dlp", "--newline", "-o", out_template, url]

    if quality_key == "audio":
        cmd += ["-f", selector, "-x", "--audio-format", "mp3", "--audio-quality", "0"]
    else:
        cmd += ["-f", selector, "--merge-output-format", "mp4"]

    progress = subprocess.Popen(
        [
            "zenity", "--progress",
            "--title=Завантаження відео з YouTube",
            f"--text=Завантажую: {title}",
            "--width=400", "--auto-close", "--auto-kill",
        ],
        stdin=subprocess.PIPE, text=True,
    )

    proc = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1,
    )

    percent_re = re.compile(r"\[download\]\s+([\d.]+)%")
    last_lines = []
    try:
        for line in proc.stdout:
            last_lines.append(line.rstrip())
            last_lines = last_lines[-30:]
            match = percent_re.search(line)
            if match and progress.stdin and not progress.stdin.closed:
                try:
                    progress.stdin.write(f"{int(float(match.group(1)))}\n")
                    progress.stdin.flush()
                except BrokenPipeError:
                    pass
    finally:
        proc.wait()
        if progress.stdin and not progress.stdin.closed:
            try:
                progress.stdin.write("100\n")
                progress.stdin.close()
            except BrokenPipeError:
                pass
        progress.wait()

    if proc.returncode != 0:
        zenity_error("Завантаження не вдалося:\n\n" + "\n".join(last_lines[-15:]))
        sys.exit(1)

    zenity_info(f"Відео завантажено у папку:\n{folder}")


def main():
    check_deps()
    url = ask_url()
    info = fetch_info(url)
    options = build_quality_options(info)
    quality_key, selector = ask_quality(options)
    folder = ask_folder()
    download(url, quality_key, selector, folder, info.get("title", url))


if __name__ == "__main__":
    main()

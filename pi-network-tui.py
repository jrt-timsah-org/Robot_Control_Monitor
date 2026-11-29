#!/usr/bin/env python3
"""Manage NetworkManager profiles on a mounted Raspberry Pi OS SD card."""

import argparse
import configparser
import getpass
import io
import ipaddress
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import uuid
import warnings


PROFILE_DIR = Path("etc/NetworkManager/system-connections")
WIFI = ("wifi", "802-11-wireless")
ETHERNET = ("ethernet", "802-3-ethernet")
SECURITY = ("wifi-security", "802-11-wireless-security")
ESCAPES = {"s": " ", "n": "\n", "r": "\r", "t": "\t", "\\": "\\"}


def keyfile():
    return configparser.ConfigParser(
        interpolation=None, delimiters=("=",), comment_prefixes=("#",),
        default_section=None, empty_lines_in_values=False,
    )


def escape(value):
    return value.replace("\\", "\\\\").replace(" ", r"\s")


def unescape(value):
    return re.sub(r"\\([snrt\\])", lambda match: ESCAPES[match[1]], value)


def preserve_trailing_spaces(stream):
    # ConfigParser strips trailing whitespace, which GLib preserves in values.
    for line in stream:
        line = line.rstrip("\r\n")
        if "=" in line and not line.lstrip().startswith(("#", "[")):
            line = re.sub(r"[ \t]+$", lambda match: escape(match[0]).replace("\t", r"\t"), line)
        yield line


def ask(label, default=None):
    prompt = label if default is None else f"{label} [{default}]"
    value = input(f"{prompt}> ")
    if not value and default is not None:
        return default
    if value and not value.isprintable():
        raise ValueError("制御文字は入力できません")
    return value


def choice(label, options, default=None):
    value = ask(label, default)
    if value not in options:
        raise ValueError("選択肢にある値を入力してください")
    return value


def resolve_card(path):
    if path is None:
        candidates = {
            candidate.resolve()
            for parent in (Path("/media"), Path("/run/media"))
            for candidate in parent.glob("*/*")
            if candidate.is_mount() and (candidate / "etc/rpi-issue").is_file()
        }
        if len(candidates) != 1:
            raise ValueError("SD の rootfs をマウントして、そのパスを引数で指定してください")
        root = candidates.pop()
    else:
        root = path.resolve(strict=True)
    directory = root / PROFILE_DIR
    if (
        root == Path("/") or not root.is_mount() or directory.resolve() != directory
        or not (root / "etc/rpi-issue").is_file() or not directory.is_dir()
    ):
        raise ValueError("マウント済みの Raspberry Pi OS の rootfs を指定してください")
    return directory


def section_name(profile, names):
    return next((name for name in names if name in profile), names[0])


def profile_type(profile):
    kind = profile.get("connection", "type", fallback="")
    if kind in WIFI and profile.get(section_name(profile, WIFI), "mode", fallback="infrastructure") == "infrastructure":
        return "Wi-Fi"
    if kind in ETHERNET and not profile.get("connection", "controller", fallback=profile.get("connection", "master", fallback="")):
        return "有線"
    return None


def load_profiles(directory):
    profiles = []
    for path in sorted(directory.glob("*.nmconnection")):
        if path.is_symlink() or not path.is_file():
            continue
        profile = keyfile()
        try:
            with path.open(encoding="utf-8") as stream:
                profile.read_file(preserve_trailing_spaces(stream))
            if not profile_type(profile):
                continue
            if not profile["connection"]["id"]:
                raise ValueError("missing connection name")
            auto_connects(profile)
            priority = profile["connection"].getint("autoconnect-priority", fallback=0)
            if not -999 <= priority <= 999:
                raise ValueError("invalid priority")
        except (OSError, ValueError, KeyError, configparser.Error):
            print(f"読めないプロファイルをスキップしました ({path.name!r})")
            continue
        profiles.append((path, profile))
    return profiles


def describe(profile):
    name = unescape(profile["connection"].get("id", ""))
    kind = profile_type(profile)
    if kind == "Wi-Fi":
        raw = profile.get(section_name(profile, WIFI), "ssid", fallback="")
        if re.fullmatch(r"(?:[0-9]{1,3};)+", raw):
            values = [int(value) for value in raw.rstrip(";").split(";")]
            ssid = bytes(values).decode("utf-8", errors="replace") if max(values) <= 255 else raw
        else:
            ssid = unescape(raw).replace(r"\;", ";")
        if ssid and ssid != name:
            name = f"{name} / SSID {ssid}"
    auto = "自動" if auto_connects(profile) else "手動"
    priority = profile["connection"].get("autoconnect-priority", "0")
    method = profile.get("ipv4", "method", fallback="auto")
    return f"{name!r} ({kind}, {auto}, 優先度 {priority!r}, IPv4 {method!r})"


def auto_connects(profile):
    return profile["connection"].getboolean("autoconnect", fallback=True)


def choose_profile(profiles):
    value = ask("番号 (Enter で戻る)")
    if not value:
        return None
    number = int(value)
    if not 1 <= number <= len(profiles):
        raise ValueError("一覧にある番号を入力してください")
    return profiles[number - 1]


def save_profile(path, profile):
    serialized = io.StringIO()
    profile.write(serialized, space_around_delimiters=False)
    contents = serialized.getvalue()
    check = subprocess.run(
        ["nmcli", "--offline", "connection", "modify", "connection.id", unescape(profile["connection"]["id"])],
        input=contents, text=True, capture_output=True, timeout=10,
    )
    if check.returncode:
        raise ValueError("NetworkManager が設定を検証できなかったため、保存を中止しました")
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(contents)
            stream.flush()
            os.fsync(stream.fileno())
            stream.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
    flush_directory(path.parent)


def flush_directory(directory):
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def set_ssid(profile, ssid):
    payload = ssid.encode("utf-8")
    if not 1 <= len(payload) <= 32:
        raise ValueError("SSID は UTF-8 で1〜32バイトです")
    # Byte-list form avoids ambiguity for literal semicolons and backslashes.
    profile[section_name(profile, WIFI)]["ssid"] = "".join(f"{byte};" for byte in payload)


def set_security(profile):
    section = section_name(profile, SECURITY)
    current = profile.get(section, "key-mgmt", fallback="")
    if (section in profile and current not in ("wpa-psk", "sae")) or "802-1x" in profile:
        raise ValueError("既存の特殊な認証方式はこのメニューで変更できません")
    mode = choice("認証 (1 WPA2 Personal / 2 WPA3 Personal / 3 オープン)", ("1", "2", "3"))
    if mode == "3":
        profile.remove_section(section)
        profile[section_name(profile, WIFI)].pop("security", None)
        return
    method = {"1": "wpa-psk", "2": "sae"}[mode]
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        password = getpass.getpass("Wi-Fi パスワード (非表示)> ")
    size = len(password.encode("utf-8"))
    raw_psk = method == "wpa-psk" and re.fullmatch(r"[0-9a-fA-F]{64}", password)
    if not password.isprintable() or not (8 <= size <= 63 or raw_psk):
        raise ValueError("パスワードは8〜63バイトです。WPA2 は64桁の16進数も使えます")
    if method != current:
        profile[section] = {}
    profile[section]["key-mgmt"] = method
    profile[section]["psk"] = escape(password)
    profile[section].pop("psk-flags", None)


def set_ipv4(profile):
    method = choice("IPv4 (1 DHCP / 2 固定IP / 3 無効)", ("1", "2", "3"))
    current = dict(profile["ipv4"]) if "ipv4" in profile else {}
    parts = re.split("[,;]", current.get("address1", ""), maxsplit=1)
    primary = parts[0]
    old_gateway = current.get("gateway", parts[1] if len(parts) > 1 else "")
    if method == "2":
        address = ask("IPv4 アドレス/CIDR (例 192.168.1.20/24)", primary or None)
        if "/" not in address:
            raise ValueError("アドレスの末尾に /24 などのプレフィックスを指定してください")
        address = str(ipaddress.IPv4Interface(address))
        gateway = ask("ゲートウェイ (- でなし)", old_gateway or "-")
        if gateway != "-":
            gateway = str(ipaddress.IPv4Address(gateway))
        current["address1"] = address
        current.pop("gateway", None)
        if gateway != "-":
            current["gateway"] = gateway
    else:
        for key in tuple(current):
            if re.fullmatch(r"address\d+(_options)?", key) or key == "gateway":
                current.pop(key)
    current["method"] = {"1": "auto", "2": "manual", "3": "disabled"}[method]
    profile["ipv4"] = current


def set_dns(profile):
    current = dict(profile["ipv4"]) if "ipv4" in profile else {"method": "auto"}
    old = current.get("dns", "").rstrip(";").replace(";", ", ")
    value = ask("IPv4 DNS (カンマ区切り、- で自動)", old or "-")
    if value == "-":
        current.pop("dns", None)
        current.pop("ignore-auto-dns", None)
    else:
        addresses = [str(ipaddress.IPv4Address(item.strip())) for item in value.split(",")]
        current["dns"] = ";".join(addresses) + ";"
        current["ignore-auto-dns"] = "true"
    profile["ipv4"] = current


def create_profile(directory):
    kind = choice("接続 (1 Wi-Fi / 2 有線)", ("1", "2"))
    if kind == "1":
        name = ask("SSID")
        interface = None
    else:
        interface = ask("インターフェース", "eth0")
        name = ask("接続名", interface)
    ident = str(uuid.uuid4())
    profile = keyfile()
    profile["connection"] = {"id": escape(name), "uuid": ident, "type": "wifi" if kind == "1" else "ethernet"}
    profile["ipv4"] = {"method": "auto"}
    profile["ipv6"] = {"method": "auto"}
    if kind == "1":
        profile["wifi"] = {"mode": "infrastructure"}
        set_ssid(profile, name)
        set_security(profile)
        hidden = choice("非公開 SSID (y/n)", ("y", "n"), "n")
        profile["wifi"]["hidden"] = "true" if hidden == "y" else "false"
    else:
        profile["connection"]["interface-name"] = escape(interface)
        profile["ethernet"] = {}
    return directory / f"{ident}.nmconnection", profile


def edit_profile(path, profile):
    conn = profile["connection"]
    wifi = profile_type(profile) == "Wi-Fi"
    while True:
        print(f"\n設定中 {describe(profile)}")
        print("1 自動接続と優先度  2 IPv4アドレス  3 IPv4 DNS")
        if wifi:
            print("4 SSID  5 認証・パスワード  6 非公開SSID")
        print("s 保存  0 キャンセル")
        try:
            fields = ("0", "1", "2", "3", "s") + (("4", "5", "6") if wifi else ())
            action = choice("設定項目", fields, "0")
            if action == "0":
                return
            if action == "s":
                save_profile(path, profile)
                print("保存しました")
                return
            if action == "1":
                auto = choice("自動接続 (y/n)", ("y", "n"), "y" if auto_connects(profile) else "n")
                priority = int(ask("優先度 (-999〜999)", conn.get("autoconnect-priority", "0")))
                if not -999 <= priority <= 999:
                    raise ValueError("優先度は -999〜999 で指定してください")
                conn.update({"autoconnect": "true" if auto == "y" else "false", "autoconnect-priority": str(priority)})
            elif action == "2":
                set_ipv4(profile)
            elif action == "3":
                set_dns(profile)
            elif wifi and action == "4":
                set_ssid(profile, ask("新しい SSID"))
            elif wifi and action == "5":
                set_security(profile)
            elif wifi and action == "6":
                hidden = choice("非公開 SSID (y/n)", ("y", "n"))
                profile[section_name(profile, WIFI)]["hidden"] = "true" if hidden == "y" else "false"
        except ValueError as error:
            print(f"設定エラー: {error}")


def prefer(path, profile, profiles):
    if profile_type(profile) != "Wi-Fi":
        raise ValueError("優先切替は Wi-Fi プロファイルを選んでください")
    highest = max((
        other["connection"].getint("autoconnect-priority", fallback=0)
        for other_path, other in profiles
        if other_path != path and profile_type(other) == "Wi-Fi" and auto_connects(other)
    ), default=0)
    if highest == 999:
        raise ValueError("別の Wi-Fi が優先度999です。そのプロファイルの優先度を下げてください")
    profile["connection"].update({"autoconnect": "true", "autoconnect-priority": str(max(0, highest + 1))})
    save_profile(path, profile)
    print("次回起動時の優先 Wi-Fi に設定しました")


def menu(directory):
    while True:
        print(f"\nRaspberry Pi ネットワーク設定\nSD: {directory.parents[2]}")
        profiles = load_profiles(directory)
        for number, (_, profile) in enumerate(profiles, 1):
            print(f" {number:>2}  {describe(profile)}")
        if not profiles:
            print("Wi-Fi / 有線プロファイルなし")
        print("\n1 追加  2 編集  3 優先Wi-Fi切替  4 削除  0 終了")
        try:
            action = choice("操作", ("0", "1", "2", "3", "4"), "0")
            if action == "0":
                return
            if action == "1":
                path, profile = create_profile(directory)
                save_profile(path, profile)
                print("追加しました")
                continue
            if not profiles:
                print("最初にプロファイルを追加してください")
                continue
            selected = choose_profile(profiles)
            if selected is None:
                continue
            path, profile = selected
            if action == "2":
                edit_profile(path, profile)
            elif action == "3":
                prefer(path, profile, profiles)
            elif choice(f"{describe(profile)} を削除 (y/n)", ("y", "n"), "n") == "y":
                path.unlink()
                flush_directory(directory)
                print("削除しました")
        except (ValueError, OSError, subprocess.TimeoutExpired, getpass.GetPassWarning) as error:
            print(f"操作できませんでした: {error}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("rootfs", nargs="?", type=Path, help="mounted Pi root filesystem (auto-detected if omitted)")
    args = parser.parse_args()
    if os.geteuid() != 0:
        parser.exit(1, "sudo で実行してください\n")
    if not (sys.stdin.isatty() and sys.stderr.isatty()):
        parser.exit(1, "対話型の端末で実行してください\n")
    if not shutil.which("nmcli"):
        parser.exit(1, "このPCに NetworkManager の nmcli をインストールしてください\n")
    try:
        menu(resolve_card(args.rootfs))
    except (ValueError, OSError) as error:
        parser.exit(1, f"{error}\n")
    except (KeyboardInterrupt, EOFError):
        print()


if __name__ == "__main__":
    main()

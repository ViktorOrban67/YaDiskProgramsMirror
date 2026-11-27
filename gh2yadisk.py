#!/usr/bin/env python3
"""Зеркалирует релизные APK из чужих GitHub-репозиториев на Яндекс Диск.

Только стандартная библиотека, pip не нужен.
Запуск: python3 gh2yadisk.py   (конфиг и состояние лежат рядом со скриптом)
"""
import bz2
import gzip
import hashlib
import json
import lzma
import os
import re
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG = os.path.join(HERE, "config.json")
STATE = os.path.join(HERE, "state.json")
YA = "https://cloud-api.yandex.net/v1/disk"


def load(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def http(method, url, headers=None, data=None, timeout=60):
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    return urllib.request.urlopen(req, timeout=timeout)


def gh_latest(repo, token=None, prerelease=False):
    h = {"Accept": "application/vnd.github+json", "User-Agent": "gh2yadisk"}
    if token:
        h["Authorization"] = f"Bearer {token}"
    if not prerelease:
        with http("GET", f"https://api.github.com/repos/{repo}/releases/latest", h) as r:
            return json.load(r)
    # /releases/latest не отдаёт пре-релизы (и даёт 404, если есть только они),
    # поэтому берём список и выбираем самый свежий не-черновик.
    with http("GET", f"https://api.github.com/repos/{repo}/releases?per_page=10", h) as r:
        for rel in json.load(r):
            if not rel.get("draft"):
                return rel
    raise RuntimeError("в репозитории нет опубликованных релизов")


def fdroid_latest(package):
    """Последняя предлагаемая версия из F-Droid в том же виде, что и релиз GitHub."""
    with http("GET", f"https://f-droid.org/api/v1/packages/{package}",
              {"User-Agent": "gh2yadisk"}) as r:
        info = json.load(r)
    code = info["suggestedVersionCode"]
    name = next((p["versionName"] for p in info.get("packages", [])
                 if p["versionCode"] == code), str(code))
    apk = f"{package}_{code}.apk"
    return {
        "tag_name": f"{name} ({code})",
        "assets": [{
            "name": apk,
            "browser_download_url": f"https://f-droid.org/repo/{apk}",
            "updated_at": None,
        }],
    }


def mozilla_android(abi):
    """Официальный Firefox для Android с archive.mozilla.org (ищем по листингу каталогов)."""
    base = "https://archive.mozilla.org/pub/fenix/releases/"

    def links(url):
        with http("GET", url, {"User-Agent": "gh2yadisk"}) as r:
            html = r.read().decode("utf-8", "replace")
        return [urllib.parse.urljoin(url, h) for h in re.findall(r'href="([^"?#]+)"', html)]

    versions = []
    for u in links(base):
        m = re.search(r"/releases/(\d+(?:\.\d+)+)/$", u)
        if m:
            versions.append(m.group(1))
    if not versions:
        raise RuntimeError("не удалось найти версии в " + base)
    ver = max(versions, key=lambda v: tuple(int(x) for x in v.split(".")))

    build = next((u for u in links(f"{base}{ver}/android/")
                  if u.endswith(f"-android-{abi}/") and "/fenix-" in u), None)
    if not build:
        raise RuntimeError(f"нет сборки {abi} для версии {ver}")
    apk = next((u for u in links(build) if u.endswith(".apk")), None)
    if not apk:
        raise RuntimeError(f"в {build} нет APK")
    return {
        "tag_name": ver,
        "assets": [{
            "name": urllib.parse.unquote(apk.rsplit("/", 1)[1]),
            "browser_download_url": apk,
            "updated_at": None,
        }],
    }


UA = {"User-Agent": "gh2yadisk"}


def vkey(v):
    """Грубый ключ для сравнения версий: все числа из строки подряд."""
    return tuple(int(x) for x in re.findall(r"\d+", v))


def one_asset(tag, name, url, updated=None, sha256=None, mirrors=()):
    return {"tag_name": tag, "assets": [{
        "name": name, "browser_download_url": url, "mirrors": list(mirrors),
        "updated_at": updated, "sha256": sha256,
    }]}


# Firefox для компьютеров: папка на archive.mozilla.org и имя файла.
MOZ_DESKTOP = {
    "win64":   ("win64",        "Firefox Setup {v}.exe"),   # полный офлайн-установщик x64
    "mac":     ("mac",          "Firefox {v}.dmg"),         # универсальный (Intel + Apple Silicon)
    "linux64": ("linux-x86_64", "firefox-{v}.tar.xz"),      # архив для любого дистрибутива
}


def mozilla_desktop(osname, lang="en-US"):
    if osname not in MOZ_DESKTOP:
        raise ValueError(f"mozilla_desktop: ожидается одно из {', '.join(MOZ_DESKTOP)}")
    with http("GET", "https://product-details.mozilla.org/1.0/firefox_versions.json", UA) as r:
        ver = json.load(r)["LATEST_FIREFOX_VERSION"]
    folder, pattern = MOZ_DESKTOP[osname]
    name = pattern.format(v=ver)
    base = f"https://archive.mozilla.org/pub/firefox/releases/{ver}"
    sha = None
    try:  # контрольные суммы Mozilla; если файла нет, просто не проверяем
        with http("GET", f"{base}/SHA256SUMS", UA) as r:
            for line in r.read().decode("utf-8", "replace").splitlines():
                h, _, path = line.partition("  ")
                if path.strip() == f"{folder}/{lang}/{name}":
                    sha = h.strip()
                    break
    except urllib.error.HTTPError:
        pass
    url = f"{base}/{folder}/{lang}/{urllib.parse.quote(name)}"
    return one_asset(ver, name, url, sha256=sha)


def apt_latest(package, repo="https://packages.mozilla.org/apt", suite="mozilla",
               component="main", arch="amd64"):
    """Последний .deb пакета из APT-репозитория (по файлу Packages)."""
    repo = repo.rstrip("/")
    base = f"{repo}/dists/{suite}/{component}/binary-{arch}/Packages"
    text = None
    for suffix, unpack in ((".gz", gzip.decompress), ("", bytes)):
        try:
            with http("GET", base + suffix, UA, timeout=120) as r:
                text = unpack(r.read()).decode("utf-8", "replace")
            break
        except urllib.error.HTTPError as e:
            if e.code != 404:
                raise
    if text is None:
        raise RuntimeError(f"не найден индекс Packages: {base}")
    best = None
    for block in text.split("\n\n"):
        f = dict(re.findall(r"^([A-Za-z0-9-]+): (.*)$", block, re.M))
        if f.get("Package") == package and (best is None or vkey(f["Version"]) > vkey(best["Version"])):
            best = f
    if not best:
        raise RuntimeError(f"пакета {package} нет в {base}")
    fn = best["Filename"]
    return one_asset(best["Version"], fn.rsplit("/", 1)[1], f"{repo}/{fn}", sha256=best.get("SHA256"))


def rpm_latest(package, repo="https://packages.mozilla.org/rpm/firefox", arch="x86_64"):
    """Последний .rpm пакета из RPM-репозитория (по repodata)."""
    repo = repo.rstrip("/")
    with http("GET", f"{repo}/repodata/repomd.xml", UA) as r:
        md = ET.fromstring(r.read())
    href = None
    for d in md.findall("{http://linux.duke.edu/metadata/repo}data"):
        if d.get("type") == "primary":
            href = d.find("{http://linux.duke.edu/metadata/repo}location").get("href")
    if not href:
        raise RuntimeError("в repomd.xml нет списка пакетов (primary)")
    with http("GET", f"{repo}/{href}", UA, timeout=180) as r:
        raw = r.read()
    if href.endswith(".gz"):
        raw = gzip.decompress(raw)
    elif href.endswith(".xz"):
        raw = lzma.decompress(raw)
    elif href.endswith(".bz2"):
        raw = bz2.decompress(raw)
    elif href.endswith(".zst"):
        try:
            from compression import zstd  # есть в Python 3.14+
        except ImportError:
            raise RuntimeError("список пакетов сжат zstd, для него нужен Python 3.14+")
        raw = zstd.decompress(raw)
    c = "{http://linux.duke.edu/metadata/common}"
    best = None
    for p in ET.fromstring(raw).findall(c + "package"):
        if p.findtext(c + "name") != package or p.findtext(c + "arch") not in (arch, "noarch"):
            continue
        v = p.find(c + "version")
        key = (int(v.get("epoch") or 0), vkey(v.get("ver")), vkey(v.get("rel")))
        if best is None or key > best[0]:
            best = (key, p, v)
    if not best:
        raise RuntimeError(f"пакета {package} ({arch}) нет в {repo}")
    _, p, v = best
    loc = p.find(c + "location").get("href")
    cs = p.find(c + "checksum")
    sha = cs.text.strip() if cs is not None and cs.get("type") == "sha256" else None
    return one_asset(f"{v.get('ver')}-{v.get('rel')}", loc.rsplit("/", 1)[1], f"{repo}/{loc}", sha256=sha)


# Зеркала Arch по умолчанию: российское и общее. Пробуются по порядку.
ARCH_MIRRORS = ["https://mirror.yandex.ru/archlinux", "https://geo.mirror.pkgbuild.com"]


def pacman_latest(package, repo="Extra", arch="x86_64", mirrors=None):
    """Пакет из официальных репозиториев Arch Linux (версию узнаём на archlinux.org)."""
    q = urllib.parse.urlencode({"name": package, "repo": repo, "arch": arch})
    with http("GET", f"https://archlinux.org/packages/search/json/?{q}", UA) as r:
        results = json.load(r)["results"]
    if not results:
        raise RuntimeError(f"пакета {package} нет в репозитории {repo} ({arch})")
    p = results[0]
    urls = [f"{m.rstrip('/')}/{p['repo'].lower()}/os/{p['arch']}/{p['filename']}"
            for m in (mirrors or ARCH_MIRRORS)]
    return one_asset(f"{p['pkgver']}-{p['pkgrel']}", p["filename"], urls[0],
                     updated=p.get("last_update"), mirrors=urls[1:])


def source_label(app):
    """Короткое имя источника: оно же ключ состояния и подпись в выводе."""
    if app.get("repo"):
        return app["repo"]
    if app.get("fdroid"):
        return "fdroid:" + app["fdroid"]
    if app.get("mozilla_android"):
        return "mozilla-android:" + app["mozilla_android"]
    if app.get("mozilla_desktop"):
        return f"mozilla-desktop:{app['mozilla_desktop']}:{app.get('lang', 'en-US')}"
    for kind in ("apt", "rpm", "pacman"):
        if app.get(kind):
            return f"{kind}:{app[kind]}"
    raise KeyError("в блоке нет источника: нужен repo, fdroid, mozilla_android, "
                   "mozilla_desktop, apt, rpm или pacman")


def fetch_release(app, gh_token):
    if app.get("repo"):
        return gh_latest(app["repo"], gh_token, app.get("prerelease", False))
    if app.get("fdroid"):
        return fdroid_latest(app["fdroid"])
    if app.get("mozilla_android"):
        return mozilla_android(app["mozilla_android"])
    if app.get("mozilla_desktop"):
        return mozilla_desktop(app["mozilla_desktop"], app.get("lang", "en-US"))
    if app.get("apt"):
        kw = {k: app[k] for k in ("suite", "component", "arch") if k in app}
        if "repo_url" in app:
            kw["repo"] = app["repo_url"]
        return apt_latest(app["apt"], **kw)
    if app.get("rpm"):
        kw = {k: app[k] for k in ("arch",) if k in app}
        if "repo_url" in app:
            kw["repo"] = app["repo_url"]
        return rpm_latest(app["rpm"], **kw)
    return pacman_latest(app["pacman"], app.get("pacman_repo", "Extra"),
                         app.get("arch", "x86_64"), app.get("mirrors"))


def pick_asset(release, pattern):
    rx = re.compile(pattern)
    for a in release.get("assets", []):
        if rx.search(a["name"]):
            return a
    return None


def download(url, dest):
    sha = hashlib.sha256()
    with http("GET", url, {"User-Agent": "gh2yadisk"}, timeout=120) as r, open(dest, "wb") as f:
        while chunk := r.read(1 << 20):
            f.write(chunk)
            sha.update(chunk)
    return sha.hexdigest()


class Disk:
    def __init__(self, token):
        self.h = {"Authorization": f"OAuth {token}"}

    def _call(self, method, endpoint, **params):
        url = f"{YA}/{endpoint}?{urllib.parse.urlencode(params)}"
        try:
            with http(method, url, self.h) as r:
                body = r.read()
                return json.loads(body) if body else {}
        except urllib.error.HTTPError as e:
            if e.code == 409 and method == "PUT" and endpoint == "resources":
                return {}  # папка уже существует
            raise

    def ensure_dir(self, path):
        self._call("PUT", "resources", path=path)

    def upload(self, local, remote):
        href = self._call("GET", "resources/upload", path=remote, overwrite="true")["href"]
        with open(local, "rb") as f:
            size = os.path.getsize(local)
            h = {"Content-Length": str(size)}
            req = urllib.request.Request(href, data=f, method="PUT", headers=h)
            urllib.request.urlopen(req, timeout=600).close()

    def delete(self, remote):
        try:
            self._call("DELETE", "resources", path=remote, permanently="true")
        except urllib.error.HTTPError as e:
            if e.code != 404:
                raise

    def publish(self, remote):
        self._call("PUT", "resources/publish", path=remote)
        return self._call("GET", "resources", path=remote, fields="public_url").get("public_url")


def main():
    cfg = load(CONFIG, None)
    if not cfg:
        sys.exit(f"Нет {CONFIG}")
    state = load(STATE, {})
    disk = Disk(cfg["yandex_token"])
    base = cfg.get("disk_folder", "app:/")
    gh_token = cfg.get("github_token") or None
    root = base.rstrip("/")
    if root not in ("app:", "disk:"):
        disk.ensure_dir(root)

    for app in cfg["apps"]:
        try:
            repo = source_label(app)
        except KeyError as e:
            print(f"ОШИБКА в config.json: {e.args[0]} (блок: {app})", file=sys.stderr)
            continue
        rules = app.get("assets")
        if rules is None:
            if "asset_regex" in app:  # старый формат: один файл на репозиторий
                rules = [{"regex": app["asset_regex"], "target_name": app.get("target_name")}]
            else:  # не GitHub: файл один, шаблон не нужен
                rx = r"\.apk$" if (app.get("fdroid") or app.get("mozilla_android")) else r"."
                rules = [{"regex": rx, "target_name": app.get("target_name")}]
        folder = root + ("/" + app["folder"].strip("/") if app.get("folder") else "")

        try:
            rel = fetch_release(app, gh_token)
            if folder != root:
                disk.ensure_dir(folder)
        except Exception as e:  # один сломанный репозиторий не должен ронять остальные
            print(f"[{repo}] ОШИБКА: {e}", file=sys.stderr)
            continue
        tag = rel["tag_name"]

        for rule in rules:
            key = f"{repo}|{rule['regex']}"
            try:
                asset = pick_asset(rel, rule["regex"])
                if not asset:
                    names = ", ".join(a["name"] for a in rel.get("assets", []))
                    print(f"[{repo}] нет файла под {rule['regex']!r}. В релизе есть: {names}")
                    continue

                st = state.get(key, {})
                # Тег у «nightly»-релизов часто не меняется, а файл внутри обновляют,
                # поэтому сравниваем ещё и время обновления файла.
                updated = asset.get("updated_at")
                unchanged = (
                    st.get("tag") == tag
                    and st.get("asset") == asset["name"]
                    and (not st.get("updated") or st.get("updated") == updated)
                )
                if unchanged:
                    print(f"[{repo}] {asset['name']}: без изменений ({tag})")
                    continue

                print(f"[{repo}] {asset['name']}: {st.get('tag')} -> {tag}")
                name = rule.get("target_name") or asset["name"]
                remote = folder + "/" + name

                with tempfile.TemporaryDirectory() as tmp:
                    local = os.path.join(tmp, name)
                    sha = None
                    err = None
                    for dl_url in [asset["browser_download_url"]] + asset.get("mirrors", []):
                        try:
                            sha = download(dl_url, local)
                            break
                        except Exception as e:
                            err = e
                            print(f"[{repo}] {dl_url}: {e}", file=sys.stderr)
                    if sha is None:
                        raise err
                    want = asset.get("sha256")
                    if want and want.lower() != sha:
                        raise RuntimeError(f"sha256 не совпал: ожидали {want}, получили {sha}")
                    disk.upload(local, remote)

                # Если имя файла меняется между версиями, старый файл удаляем.
                old = st.get("remote")
                if old and old != remote:
                    disk.delete(old)

                url = st.get("public_url") if old == remote else None
                if not url:
                    url = disk.publish(remote)

                state[key] = {
                    "tag": tag, "asset": asset["name"], "remote": remote,
                    "updated": updated, "sha256": sha, "public_url": url,
                }
                with open(STATE, "w", encoding="utf-8") as f:
                    json.dump(state, f, ensure_ascii=False, indent=2)
                print(f"[{repo}] готово{' (sha256 проверен)' if want else ''}: {url}")
            except Exception as e:
                print(f"[{repo}] {rule['regex']!r}: ОШИБКА: {e}", file=sys.stderr)


if __name__ == "__main__":
    main()

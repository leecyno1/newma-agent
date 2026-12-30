"""Read-only project recipe interchange. Nothing in the manifest is executable."""
import hashlib
import json
import re
import unicodedata


def require(condition):
    if not condition:
        raise ValueError("项目插件格式、大小或摘要不匹配")


def fields(value, *keys):
    require(isinstance(value, dict) and set(value) == set(keys))


def string(value, limit, required=False):
    require(isinstance(value, str) and "\x00" not in value)
    require(len(value.encode("utf-16-le")) <= 2 * limit)
    if required:
        require(value.strip())
    return value


def decode(bundle):
    fields(bundle, "manifest", "digest")
    data = bundle["manifest"]
    fields(data, "format", "name", "soul", "skills", "bot", "page")
    require(data["format"] == "newma.project-plugin/v1")
    name = string(data["name"], 60, True)
    require(not re.search(r"[\n\r\t/\\]", name))
    soul = string(data["soul"], 4000)
    require(isinstance(data["skills"], list) and len(data["skills"]) <= 64)
    skills = []
    names = set()
    for skill in data["skills"]:
        fields(skill, "name", "text")
        label = unicodedata.normalize("NFC", string(skill["name"], 160, True))
        require(label == label.strip() and len(label) <= 80 and label[0].isalnum())
        require(all(c.isalnum() or c in "_ -" or unicodedata.category(c).startswith("M") for c in label))
        require(label.lower() not in names)
        names.add(label.lower())
        content = string(skill["text"], 65536)
        require(len(content.encode()) <= 65536)
        skills.append(dict(name=label, text=content))
    skills.sort(key=lambda item: item["name"].encode("utf-16-be"))
    bot = data["bot"]
    if bot is not None:
        fields(bot, "name", "agent", "instructions", "model")
        require(bot["agent"] in ("qoder", "qoder-cn", "codex", "hermes", "claude"))
        model = string(bot["model"], 128)
        require(not model or re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._:/+-]*", model))
        bot = dict(name=string(bot["name"], 32, True).strip(), agent=bot["agent"], model=model,
                   instructions=string(bot["instructions"], 4000, True).strip())
    page = data["page"]
    if page is not None:
        fields(page, "projectId", "modId")
        for key in page.values():
            require(re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", key))
        page = dict(projectId=page["projectId"], modId=page["modId"])
    require(soul.strip() or skills or bot or page)
    manifest = dict(format=data["format"], name=name.strip(), soul=soul, skills=skills, bot=bot, page=page)
    body = json.dumps(manifest, ensure_ascii=False, separators=(",", ":"))
    require(hashlib.sha256(body.encode()).hexdigest() == bundle["digest"])
    encoded = json.dumps(dict(manifest=manifest, digest=bundle["digest"]), ensure_ascii=False, separators=(",", ":"))
    require(len(encoded.encode()) <= 1048576)
    return body

# Contributing

[English](#english) · [Русский](#русский)

## English

This portfolio repository is public and synthetic-only. Contributions are welcome when they preserve the documented data contracts, deterministic no-LLM path, and privacy boundary.

Only material invented from scratch for this repository is eligible for publication. Redacting or pseudonymizing real client, employer, chat, or production data does not make it synthetic. New records must follow the [synthetic fixture contract](data/README.md); see [privacy and provenance](docs/privacy-and-provenance.md).

Before opening a pull request:

1. Use the tested Python 3.11–3.12 range and an isolated environment.
2. Never commit client/employer names, private schemas or measures, message text/IDs/URLs, identities, credentials, sessions, databases, generated state, archives, proprietary manuals/installers/screenshots, or coding-agent files such as `AGENTS.md`, `CLAUDE.md`, `.agents/`, and `.claude/`.
3. Add or update tests for behavioral changes and keep English/Russian README claims aligned.
4. Run:

   ```bash
   python -m pip install --only-binary=:all: --require-hashes -r requirements-dev.txt
   python -m pip check
   python -m pip_audit --strict --require-hashes --disable-pip --progress-spinner off -r requirements.txt -r requirements-private.txt -r requirements-dev.txt -r requirements-build.txt
   python tools/build_sample_db.py
   python -m pytest -q
   python tools/security_scan.py
   node --check web/app.js
   ```

`pyproject.toml` is the human-reviewed source of exact direct pins. Four
universal lock graphs separate the public runtime (`requirements.txt`), optional
private intake (`requirements-private.txt`), CI/development
(`requirements-dev.txt`), and the private profile's build tools
(`requirements-build.txt`). Runtime and development are wheel-only. The private
graph has exactly one source-distribution exception: pinned `pyaes==1.6.1`.
Install its pinned build backend from the build lock first, then build `pyaes`
without isolation or package-cache reuse; do not broaden the exception to another package:

```bash
python -m pip install --only-binary=:all: --require-hashes -r requirements-build.txt
python -m pip install --no-cache-dir --only-binary=:all: --no-binary=pyaes --no-build-isolation --require-hashes -r requirements-private.txt
python -m pip check
```

To change dependencies, edit the direct pins first, install the current
development lock, and regenerate all four graphs with the locked `uv` version
and the same binary policy:

```bash
python -m uv pip compile pyproject.toml --universal --generate-hashes --no-header --only-binary=:all: -o requirements.txt
python -m uv pip compile pyproject.toml --extra private --universal --generate-hashes --no-header --only-binary=:all: --no-binary=pyaes -o requirements-private.txt
python -m uv pip compile pyproject.toml --extra dev --universal --generate-hashes --no-header --only-binary=:all: -o requirements-dev.txt
python -m uv pip compile --group build --universal --generate-hashes --no-header --only-binary=:all: -o requirements-build.txt
git diff -- pyproject.toml requirements.txt requirements-private.txt requirements-dev.txt requirements-build.txt
```

Every transitive entry must remain exactly pinned and carry reviewed SHA-256
artifact hashes. Review the lock diff, audit each exposure profile, and re-run
the full verification block after regeneration:

```bash
python -m pip_audit --strict --require-hashes --disable-pip --progress-spinner off -r requirements.txt -r requirements-private.txt -r requirements-dev.txt -r requirements-build.txt
```

Maintainers performing a protected release must populate the ignored `.privacy-patterns.txt` with real organization markers, run `python tools/security_scan.py --require-private-patterns`, and never commit that file. Do not weaken `.gitignore`, the publication scanner, or CI permissions/check coverage without explicit security review.

Report vulnerabilities through GitHub's private security advisory flow described in [SECURITY.md](SECURITY.md), not a public issue.

## Русский

Этот портфельный репозиторий публичный и использует только синтетические данные. Изменения должны сохранять контракты данных, детерминированный режим без LLM и границу приватности.

Публиковать можно только материал, придуманный с нуля для этого репозитория. Удаление имён или псевдонимизация реальных данных клиента, работодателя, чата или production не превращает их в синтетические. Новые записи должны соответствовать [контракту синтетических данных](data/README.md); подробнее — в документе [privacy and provenance](docs/privacy-and-provenance.md).

Перед pull request:

1. Используйте проверенный диапазон Python 3.11–3.12 и отдельное окружение.
2. Не добавляйте в Git имена клиента или работодателя, приватные схемы и меры, тексты/ID/URL сообщений, личности, учётные данные, сессии, базы, сгенерированное состояние, архивы, закрытые руководства/инсталляторы/скриншоты и файлы coding agents: `AGENTS.md`, `CLAUDE.md`, `.agents/`, `.claude/`.
3. Дополняйте тесты при изменении поведения и синхронизируйте утверждения в английском и русском README.
4. Выполните команды проверки из английского раздела выше.

`pyproject.toml` хранит проверяемые человеком прямые версии. Четыре
универсальных SHA-256 lock-графа разделяют публичный runtime
(`requirements.txt`), private intake (`requirements-private.txt`),
CI/development (`requirements-dev.txt`) и build-инструменты
(`requirements-build.txt`). Runtime и development используют только wheels.
Единственное sdist-исключение private-графа — закреплённый `pyaes==1.6.1`: его
собирают без изоляции и package-cache только после hash-locked wheel-only установки
закреплённого build-профиля. Зависимости меняются только через правку прямых версий,
регенерацию всех четырёх файлов закреплённой версией `uv` с той же binary
policy, просмотр diff, аудит каждого профиля и повтор полного набора проверок из
английского раздела.

При защищённом релизе maintainer заполняет игнорируемый `.privacy-patterns.txt` реальными маркерами организации, выполняет `python tools/security_scan.py --require-private-patterns` и никогда не коммитит этот файл. Ослаблять `.gitignore`, publication scanner или разрешения и покрытие CI можно только после явного security review.

Уязвимости сообщайте через приватный GitHub security advisory согласно [SECURITY.md](SECURITY.md), а не через публичный issue.

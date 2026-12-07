#!/bin/sh
set -eu

# Pre-filled by https://ledgermind.org/install-cloud.sh?agent=<id[,id...]>&memory=<mode>&language=<tag>.
# The link serves this same script with the chosen agents, memory format, and
# semantic language, so `curl <link> | sh` installs and connects without extra flags.
DEFAULT_AGENT=""
DEFAULT_MEMORY="shared"
DEFAULT_LANGUAGE="en"

VERSION="${LEDGERMIND_CLOUD_VERSION:-0.6.0}"
BASE_URL="${LEDGERMIND_CLOUD_RELEASE_URL:-https://github.com/sl4m3/ledgermind/releases/download/cloud-v${VERSION}}"
DATA_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/ledgermind/cloud"
BIN_DIR="${HOME}/.local/bin"
ARCHIVE="ledgermind-cloud-${VERSION}.tar.gz"
TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT INT TERM

# Complete official ISO 639-1 primary language subtags. Keep in sync with
# ISO_639_1_CODES in lib/cloud-setup.ts; tests/cloud-setup.test.ts checks it.
ISO_639_1_CODES="
aa ab ae af ak am an ar as av ay az ba be bg bh bi bm bn bo br bs ca ce ch
co cr cs cu cv cy da de dv dz ee el en eo es et eu fa ff fi fj fo fr fy ga
gd gl gn gu gv ha he hi ho hr ht hu hy hz ia id ie ig ii ik io is it iu ja
jv ka kg ki kj kk kl km kn ko kr ks ku kv kw ky la lb lg li ln lo lt lu lv
mg mh mi mk ml mn mr ms mt my na nb nd ne ng nl nn no nr nv ny oc oj om or
os pa pi pl ps pt qu rm rn ro ru rw sa sc sd se sg si sk sl sm sn so sq sr
ss st su sv sw ta te tg th ti tk tl tn to tr ts tt tw ty ug uk ur uz ve vi
vo wa wo xh yi yo za zh zu
"

usage() {
  cat <<'EOF'
Usage: install-cloud.sh [--agent AGENT[,AGENT...]] [--memory MODE] [--language TAG] [--no-connect]

Installs the LedgerMind Cloud Connector. With --agent, the installer also
connects the selected agents and asks for the workspace API key once.

  --agent AGENT     codex, claude-code, hermes, opencode, openclaw, antigravity, cursor, copilot, windsurf, kiro, factory-droid, cline, or kilocode (comma-separated or repeated)
  --memory MODE     shared (default, workspace-wide) or isolated (per-agent)
  --language TAG    BCP-47 memory language tag, e.g. en (default), ru, de, es
  --no-connect      install only and print the connect command
  -h, --help        show this help

Download link (preselects agents, memory format, and language):
  https://ledgermind.org/install-cloud.sh?agent=codex,opencode&memory=shared&language=ru

Streamed usage:
  curl -fsSL "https://ledgermind.org/install-cloud.sh?agent=codex&memory=shared" | sh
EOF
}

agents="$DEFAULT_AGENT"
memory="$DEFAULT_MEMORY"
language="$DEFAULT_LANGUAGE"
connect=auto
while [ "$#" -gt 0 ]; do
  case "$1" in
    --agent)
      [ "$#" -ge 2 ] || { echo "--agent requires a value" >&2; exit 2; }
      [ -n "$2" ] || { echo "--agent requires a value" >&2; exit 2; }
      agents=${agents:+"$agents,"}$2
      shift 2
      ;;
    --agent=*)
      val=${1#*=}
      [ -n "$val" ] || { echo "--agent requires a value" >&2; exit 2; }
      agents=${agents:+"$agents,"}$val
      shift
      ;;
    --memory)
      [ "$#" -ge 2 ] || { echo "--memory requires a value" >&2; exit 2; }
      memory=$2
      [ -n "$memory" ] || { echo "--memory requires a value" >&2; exit 2; }
      shift 2
      ;;
    --memory=*)
      memory=${1#*=}
      [ -n "$memory" ] || { echo "--memory requires a value" >&2; exit 2; }
      shift
      ;;
    --language)
      [ "$#" -ge 2 ] || { echo "--language requires a value" >&2; exit 2; }
      language=$2
      [ -n "$language" ] || { echo "--language requires a value" >&2; exit 2; }
      shift 2
      ;;
    --language=*)
      language=${1#*=}
      [ -n "$language" ] || { echo "--language requires a value" >&2; exit 2; }
      shift
      ;;
    --connect)
      connect=yes
      shift
      ;;
    --no-connect)
      connect=no
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

case "$memory" in
  shared|isolated) ;;
  *)
    echo "Unsupported memory mode: $memory" >&2
    usage >&2
    exit 2
    ;;
esac

# The primary subtag must be an ISO 639-1 code. An optional script and region
# follow, as normalizeLanguageTag allows. The list is unquoted on purpose so it
# splits into one code per line.
language_primary=$(printf '%s' "$language" | cut -d- -f1 | tr 'A-Z' 'a-z')
if ! printf '%s' "$language" | grep -Eq '^[A-Za-z]{2}(-[A-Za-z]{4})?(-([A-Za-z]{2}|[0-9]{3}))?$' ||
  ! printf '%s\n' $ISO_639_1_CODES | grep -Fxq "$language_primary"; then
  echo "Unsupported language tag: $language" >&2
  usage >&2
  exit 2
fi

agent_list=""
if [ -n "$agents" ]; then
  old_ifs=$IFS
  IFS=,
  for item in $agents; do
    [ -n "$item" ] || continue
    case "$item" in
      codex|claude-code|hermes|opencode|openclaw|antigravity|cursor|copilot|windsurf|kiro|factory-droid|cline|kilocode) ;;
      *)
        IFS=$old_ifs
        echo "Unsupported agent: $item" >&2
        usage >&2
        exit 2
        ;;
    esac
    case " $agent_list " in
      *" $item "*) ;;
      *) agent_list=${agent_list:+"$agent_list "}$item ;;
    esac
  done
  IFS=$old_ifs
fi

if [ -n "$agent_list" ] && [ "$connect" = auto ]; then
  connect=yes
fi
if [ "$connect" = yes ] && [ -z "$agent_list" ]; then
  echo "--connect requires --agent" >&2
  exit 2
fi

command -v python3 >/dev/null 2>&1 || { echo "LedgerMind Cloud requires Python 3.10+." >&2; exit 1; }
command -v curl >/dev/null 2>&1 || { echo "LedgerMind Cloud requires curl." >&2; exit 1; }
if ! command -v sha256sum >/dev/null 2>&1 && ! command -v shasum >/dev/null 2>&1; then
  echo "LedgerMind Cloud requires sha256sum or shasum." >&2
  exit 1
fi
verify_sha256() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum -c "$1"
  else
    shasum -a 256 -c "$1"
  fi
}
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' || { echo "LedgerMind Cloud requires Python 3.10+." >&2; exit 1; }
python3 -c 'import ensurepip, venv' >/dev/null 2>&1 || { echo "LedgerMind Cloud requires the Python venv and ensurepip modules (Debian/Ubuntu: apt install python3-venv; macOS: brew install python)." >&2; exit 1; }
mkdir -p "$DATA_DIR" "$BIN_DIR"
curl -fsSL --retry 3 --retry-delay 2 "$BASE_URL/$ARCHIVE" -o "$TMP_DIR/$ARCHIVE"
curl -fsSL --retry 3 --retry-delay 2 "$BASE_URL/$ARCHIVE.sha256" -o "$TMP_DIR/$ARCHIVE.sha256"
(cd "$TMP_DIR" && verify_sha256 "$ARCHIVE.sha256")
tar -xzf "$TMP_DIR/$ARCHIVE" -C "$TMP_DIR"
python3 -m venv "$DATA_DIR/venv"
# The archive ships pinned dependency wheels, but pydantic-core is compiled per
# Python ABI. Pin the bundled pydantic release so the dependency set is decided
# by the archive, while pip is still allowed to fetch the matching ABI-specific
# pydantic-core build for the local interpreter from PyPI.
pydantic_requirement=
for wheel in "$TMP_DIR"/pydantic-*.whl; do
  [ -f "$wheel" ] || continue
  wheel_name=${wheel##*/}
  wheel_version=${wheel_name#pydantic-}
  pydantic_requirement="pydantic==${wheel_version%%-*}"
  break
done
"$DATA_DIR/venv/bin/pip" install --disable-pip-version-check --force-reinstall \
  --find-links "$TMP_DIR" $pydantic_requirement "$TMP_DIR"/ledgermind_cloud-*.whl
ln -sf "$DATA_DIR/venv/bin/ledgermind-cloud" "$BIN_DIR/ledgermind-cloud"

echo "LedgerMind Cloud Connector installed."
if [ "$connect" = yes ]; then
  # The script itself was streamed through stdin, so the connector prompt must
  # read the API key from the terminal. /dev/tty exists as a node even without a
  # controlling terminal, so probe that it can actually be opened.
  if (: </dev/tty) 2>/dev/null; then
    first=1
    for item in $agent_list; do
      if [ "$memory" = isolated ]; then
        memory_space="${item}-default"
      else
        memory_space="default"
      fi
      if [ "$first" -eq 1 ]; then
        "$DATA_DIR/venv/bin/ledgermind-cloud" connect "$item" --memory-space "$memory_space" --language "$language" </dev/tty
        first=0
      else
        "$DATA_DIR/venv/bin/ledgermind-cloud" connect "$item" --memory-space "$memory_space" --language "$language" --reuse-credentials </dev/tty
      fi
    done
    echo
    echo "Run ledgermind-cloud doctor to verify the connection."
  else
    echo "No terminal is attached, so no agent was connected." >&2
    first=1
    for item in $agent_list; do
      if [ "$memory" = isolated ]; then
        memory_space="${item}-default"
      else
        memory_space="default"
      fi
      if [ "$first" -eq 1 ]; then
        echo "Finish with: ledgermind-cloud connect $item --memory-space $memory_space --language $language" >&2
        first=0
      else
        echo "  and: ledgermind-cloud connect $item --memory-space $memory_space --language $language --reuse-credentials" >&2
      fi
    done
  fi
elif [ -n "$agent_list" ]; then
  first=1
  for item in $agent_list; do
    if [ "$memory" = isolated ]; then
      memory_space="${item}-default"
    else
      memory_space="default"
    fi
    if [ "$first" -eq 1 ]; then
      echo "Connect it with: ledgermind-cloud connect $item --memory-space $memory_space --language $language"
      first=0
    else
      echo "  and: ledgermind-cloud connect $item --memory-space $memory_space --language $language --reuse-credentials"
    fi
  done
else
  echo "Create an API key in your dashboard, then connect an agent:"
  echo "  ledgermind-cloud connect AGENT --language $language"
  echo "Supported agents: codex, claude-code, hermes, opencode, openclaw, antigravity, cursor, copilot, windsurf, kiro, factory-droid, cline, kilocode"
fi

if [ "$(uname -s)" = "Darwin" ]; then
  echo "Ensure $BIN_DIR is on your PATH (for zsh: export PATH=\"$BIN_DIR:\$PATH\" in ~/.zshrc). Then run ledgermind-cloud doctor to check connectivity."
else
  echo "Ensure $BIN_DIR is on your PATH. Then run ledgermind-cloud doctor to check connectivity."
fi

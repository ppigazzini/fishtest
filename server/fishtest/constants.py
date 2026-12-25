"""Shared constants used by schemas, utilities, and views."""

PASSWORD_MAX_LENGTH = 72

# What an API token allows, lowest first: `worker`, the calls of a worker and no
# others; `read`, the API requests that need a login; `write`, the requests that
# change data, such as a net upload; `admin`, the requests that need an approver. A
# scope allows what every scope before it allows, but `read` runs no worker. A token
# has one scope; a user holds at most one token of each.
API_TOKEN_SCOPES = ("worker", "read", "write", "admin")
# It alone has no end: a machine keeps it, and it opens nothing of the account.
WORKER_SCOPE = "worker"

PASSKEYS_MAX = 10
PASSKEY_NAME_MAX_LENGTH = 50
# A passkey signs far fewer challenges than this while one is valid.
PASSKEY_CHALLENGES_KEPT = 32
# The most NIST SP 800-63B-4, section 4.2.1.2, gives a code sent by mail.
APPROVER_RECOVERY_CODE_HOURS = 24

VALID_USERNAME_PATTERN = "[A-Za-z0-9]{2,}"

supported_compilers = ["clang++", "g++"]

supported_arches = [
    "apple-silicon",
    "armv7",
    "armv7-neon",
    "armv8",
    "armv8-dotprod",
    "e2k",
    "general-32",
    "general-64",
    "loongarch64",
    "loongarch64-lasx",
    "loongarch64-lsx",
    "ppc-32",
    "ppc-64",
    "ppc-64-altivec",
    "ppc-64-vsx",
    "riscv64",
    "x86-32",
    "x86-32-sse2",
    "x86-32-sse41-popcnt",
    "x86-64",
    "x86-64-avx2",
    "x86-64-avx512",
    "x86-64-avxvnni",
    "x86-64-bmi2",
    "x86-64-sse3-popcnt",
    "x86-64-sse41-popcnt",
    "x86-64-ssse3",
    "x86-64-vnni512",
    "x86-64-avx512icl",
]

# The shortest base time control, in seconds, of a long time control run:
# the bound RunDb filters and indexes LTC runs by, as its ltc_lower_bound.
LTC_LOWER_BOUND = 40

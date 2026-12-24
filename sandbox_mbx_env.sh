#!/usr/bin/env bash
# Multi-project shared-VM low-RAM & low-disk build environment powered by Mr. Boxington (`mbx` v2.2.0).
#
# Source this script from any checkout on a shared Linux microVM:
#   MBX_PROJECT=<projName> source sandbox_mbx_env.sh
#
# What it gives sibling checkouts sharing `MBX_SHARED_ROOT` (default `/working_dir`):
#   1. Relocates `CARGO_HOME` (`/working_dir/.cargo`) & `TMPDIR` (`/working_dir/.tmp`) off the
#      4 GiB container rootfs `/` onto `/working_dir` so crate downloads and `rustc`/`lld` temp
#      spills never trigger `/` `ENOSPC`, and sibling workers share one crate registry cache.
#   2. Content-addressed hardlink cache (`MBX_CACHE_DIR`) + `MBX_SHARE_WORKSPACE_ROOT=true` +
#      `MBX_TARGET_VIEWS=true` + `MBX_TARGET_LANES=true`: external and unchanged workspace crates
#      compile ONCE per VM and restore via 0-byte hard links with zero fingerprint thrashing.
#   3. Debuginfo stripping (`DEBUG=0`, `STRIP=debuginfo`) shrinks Rust test binaries ~10x
#      (~430 MiB -> ~35-50 MiB), preventing 15 sibling workers from exhausting `/working_dir`.
#   4. Machine-wide CPU + memory + Linux PSI scheduler (`3.5GiB`, `2` CPUs), aggressive automatic
#      disk + inode GC (`1.5GiB` max cache, `8GiB` min free floor, `30s` interval, auto-pruning of
#      stale docs/cov/orphaned `c_*` checkouts), and `mbx_disk_guard` / `mbx_cleanup_after_zip`.

_mbx_shared_root="${MBX_SHARED_ROOT:-${ZED_SHARED_ROOT:-/working_dir}}"
_mbx_ver="v2.2.0"
case "$(uname -m)" in
  aarch64|arm64)
    _mbx_arc="mbx-aarch64-unknown-linux-musl.tar.gz"
    _mbx_sha256="e333266aef198510fd0547ad9237b6bd3895337c7d1208e0b5aa16817e057464"
    ;;
  *)
    _mbx_arc="mbx-x86_64-unknown-linux-musl.tar.gz"
    _mbx_sha256="da6408db1e6f546a7193efc2f9400912d801790c9e9a36ec269bdc39a053e1cc"
    ;;
esac

_mbx_raw_proj="${MBX_PROJECT:-${PROJECT_NAME:-default}}"
_mbx_proj_slug="$(printf '%s' "${_mbx_raw_proj}" | tr -cs 'A-Za-z0-9._-' '_' | sed 's/^_//;s/_$//')"
[ -n "${_mbx_proj_slug}" ] || _mbx_proj_slug="default"

_mbx_root="${_mbx_shared_root}/.mbx"
_mbx_bin="${_mbx_root}/bin/mbx"
_mbx_shim_dir="${_mbx_root}/data/mbx/bin"

mkdir -p "${_mbx_root}/bin" "${_mbx_root}/cache" "${_mbx_root}/data" \
  "${_mbx_root}/cfg" "${_mbx_root}/shims/${_mbx_proj_slug}" \
  "${_mbx_root}/aot-rt" "${_mbx_shared_root}/.cargo" "${_mbx_shared_root}/.tmp" 2>/dev/null || true

# Relocate CARGO_HOME & TMPDIR onto the larger shared volume when available so `/` never hits ENOSPC.
if [ -d "${_mbx_shared_root}" ] && [ -w "${_mbx_shared_root}" ]; then
  _mbx_root_avail_kb="$(df -Pk / 2>/dev/null | awk 'NR==2{print $4+0}')"
  _mbx_work_avail_kb="$(df -Pk "${_mbx_shared_root}" 2>/dev/null | awk 'NR==2{print $4+0}')"
  if [ "${_mbx_work_avail_kb:-0}" -ge "${_mbx_root_avail_kb:-0}" ] || [ "${_mbx_root_avail_kb:-0}" -lt 6291456 ]; then
    if [ -d "${HOME}/.cargo/bin" ]; then
      case ":${PATH}:" in
        *":${HOME}/.cargo/bin:"*) ;;
        *) export PATH="${HOME}/.cargo/bin:${PATH}" ;;
      esac
    fi
    if [ -d "${HOME}/.cargo/registry/cache" ] && [ ! -d "${_mbx_shared_root}/.cargo/registry" ] && command -v flock >/dev/null 2>&1; then
      flock "${_mbx_root}/cargo_home.lock" bash -c '
        src="$1"; dst="$2"
        if [ -d "${src}/registry/cache" ] && [ ! -d "${dst}/registry" ]; then
          mkdir -p "${dst}/registry.tmp.$$"
          cp -a "${src}/registry/cache" "${dst}/registry.tmp.$$/cache" 2>/dev/null || true
          [ -d "${src}/registry/index" ] && cp -a "${src}/registry/index" "${dst}/registry.tmp.$$/index" 2>/dev/null || true
          mv -f "${dst}/registry.tmp.$$" "${dst}/registry" || rm -rf "${dst}/registry.tmp.$$"
        fi
        if [ -d "${dst}/registry/cache" ] && [ -d "${src}/registry/cache" ]; then
          rm -rf "${src}/registry/cache" "${src}/registry/src" 2>/dev/null || true
        fi
      ' _ "${HOME}/.cargo" "${_mbx_shared_root}/.cargo" || true
    fi
    export CARGO_HOME="${_mbx_shared_root}/.cargo"
    export TMPDIR="${_mbx_shared_root}/.tmp"
  fi
fi

# Canonical low-RAM & low-disk flags kept identical across sibling checkouts so mbx cache keys match.
export CARGO_INCREMENTAL=0
export CARGO_PROFILE_DEV_DEBUG=0
export CARGO_PROFILE_TEST_DEBUG=0
export CARGO_PROFILE_BENCH_TEST_DEBUG=0
export CARGO_PROFILE_RELEASE_DEBUG=0
export CARGO_PROFILE_DEV_STRIP=debuginfo
export CARGO_PROFILE_TEST_STRIP=debuginfo
export CARGO_PROFILE_BENCH_TEST_STRIP=debuginfo
export CARGO_PROFILE_DEV_CODEGEN_UNITS=64
export CARGO_PROFILE_TEST_CODEGEN_UNITS=64
export CARGO_PROFILE_BENCH_TEST_CODEGEN_UNITS=16
if command -v ld.lld >/dev/null 2>&1 || command -v lld >/dev/null 2>&1; then
  case " ${RUSTFLAGS:-} " in
    *"-fuse-ld=lld"*) ;;
    *) export RUSTFLAGS="${RUSTFLAGS:+${RUSTFLAGS} }-C link-arg=-fuse-ld=lld -C link-arg=-Wl,--threads=1" ;;
  esac
fi
export ZED_AOT_RT_LOW_MEM=1
export ZED_AOT_RT_CACHE_DIR="${_mbx_root}/aot-rt"

if [ ! -x "${_mbx_bin}" ] || [ ! -x "${_mbx_shim_dir}/cargo" ]; then
  if command -v flock >/dev/null 2>&1 && command -v curl >/dev/null 2>&1; then
    flock "${_mbx_root}/install.lock" bash -c '
      set -euo pipefail
      mbx_root="$1"; ver="$2"; arc="$3"; want_sha="$4"
      mbx_bin="${mbx_root}/bin/mbx"
      shim_cargo="${mbx_root}/data/mbx/bin/cargo"
      if [ ! -x "${mbx_bin}" ]; then
        tmp="$(mktemp -d "${mbx_root}/dl.XXXXXX")"
        trap "rm -rf -- \"${tmp}\"" EXIT
        url="https://github.com/jdx/mr-boxington/releases/download/${ver}/${arc}"
        curl -fsSL --connect-timeout 15 --max-time 90 "${url}" -o "${tmp}/${arc}"
        printf "%s  %s\n" "${want_sha}" "${tmp}/${arc}" | sha256sum --check --strict - >/dev/null
        tar -xzf "${tmp}/${arc}" -C "${tmp}"
        chmod +x "${tmp}/mbx"
        mv "${tmp}/mbx" "${mbx_bin}.tmp.$$"
        mv -f "${mbx_bin}.tmp.$$" "${mbx_bin}"
      fi
      if [ ! -x "${shim_cargo}" ]; then
        XDG_DATA_HOME="${mbx_root}/data" \
        XDG_CONFIG_HOME="${mbx_root}/cfg" \
        XDG_CACHE_HOME="${mbx_root}/cache" \
        "${mbx_bin}" setup --yes >/dev/null 2>&1 || true
      fi
    ' _ "${_mbx_root}" "${_mbx_ver}" "${_mbx_arc}" "${_mbx_sha256}" || true
  fi
fi

mbx_disk_guard() {
  if [ -x "${_mbx_bin}" ]; then
    rm -rf --one-file-system --preserve-root=all \
      "${_mbx_shared_root}/.zed_shared_target" \
      "${_mbx_shared_root}/.zed_shared_target_"* \
      "${_mbx_shared_root}/.shared_target_"* 2>/dev/null || true
  fi
  find "${_mbx_shared_root}/.tmp" -mindepth 1 -mmin +30 -delete 2>/dev/null || true
  find /tmp -maxdepth 1 -user "$(id -u)" ! -type s ! -type p ! -name '*.sock' ! -name 'shell*' \( -name 'rustc*' -o -name 'zed_aot_*' -o -name '*.profraw' \) -mmin +20 -exec rm -rf -- {} + 2>/dev/null || true
  # NEVER delete .cargo/registry/cache/*.crate — Cargo expects cached tarballs to remain intact.
  local d sub
  for d in "${PWD}" "${_mbx_shared_root}"/c_*; do
    [ -d "${d}" ] || continue
    for sub in build/cargo/doc target/doc build/cov target/llvm-cov-target target/debug/incremental; do
      if [ -d "${d}/${sub}" ] && [ -z "$(find "${d}/${sub}" -mmin -10 -print -quit 2>/dev/null)" ]; then
        rm -rf --one-file-system --preserve-root=all "${d}/${sub}" 2>/dev/null || true
      fi
    done
    find "${d}" -maxdepth 3 -name '*.profraw' -mmin +10 -delete 2>/dev/null || true
  done
  local allow_file="${_mbx_root}/live_allowlist.txt"
  if [ -f "${allow_file}" ] && [ -n "$(find "${allow_file}" -mmin -120 -print -quit 2>/dev/null)" ]; then
    local live_cwds base
    live_cwds="$(readlink -f /proc/[0-9]*/cwd 2>/dev/null || true)"
    for d in "${_mbx_shared_root}"/c_*; do
      [ -d "${d}" ] || continue
      base="$(basename "${d}")"
      grep -qxF "${base}" "${allow_file}" 2>/dev/null && continue
      printf '%s\n' "${live_cwds}" | grep -qF "${d}" && continue
      [ -n "$(find "${d}" -mmin -15 -print -quit 2>/dev/null)" ] && continue
      rm -rf --one-file-system --preserve-root=all "${d}" 2>/dev/null || true
    done
  fi
  local avail_kb avail_inodes
  avail_kb="$(df -Pk "${_mbx_shared_root}" 2>/dev/null | awk 'NR==2{print $4+0}')"
  avail_inodes="$(df -Pi "${_mbx_shared_root}" 2>/dev/null | awk 'NR==2{print $4+0}')"
  if { [ "${avail_kb:-0}" -lt 8388608 ] || [ "${avail_inodes:-0}" -lt 150000 ]; } && [ -x "${_mbx_bin}" ]; then
    MBX_CACHE_DIR="${_mbx_root}/cache" \
    MBX_GC_MAX_TOTAL_SIZE="${MBX_MAX_SIZE:-${ZED_MBX_MAX_SIZE:-1.5GiB}}" \
    MBX_GC_MIN_FREE_SIZE="${MBX_MIN_FREE:-${ZED_MBX_MIN_FREE:-8GiB}}" \
    "${_mbx_bin}" gc >/dev/null 2>&1 || true
  fi
  local wd="${_mbx_root}/bin/vm-disk-watchdog.sh"
  if [ -w "${_mbx_root}/bin" ] && command -v flock >/dev/null 2>&1; then
    if [ ! -x "${wd}" ]; then
      cat > "${wd}.new.$$" <<'EOF_WD'
#!/usr/bin/env bash
set -u
ROOT="${MBX_SHARED_ROOT:-/working_dir}"
MBX="${ROOT}/.mbx/bin/mbx"
ALLOW="${ROOT}/.mbx/live_allowlist.txt"
exec 9>"${ROOT}/.mbx/vm_disk_watchdog.lock" || exit 0
flock -n 9 || exit 0
while true; do
  find "${ROOT}/.tmp" -mindepth 1 -mmin +30 -delete 2>/dev/null || true
  find /tmp -maxdepth 1 -user "$(id -u)" ! -type s ! -type p ! -name '*.sock' ! -name 'shell*' \( -name 'rustc*' -o -name 'zed_aot_*' -o -name '*.profraw' \) -mmin +20 -exec rm -rf -- {} + 2>/dev/null || true
  for d in "${ROOT}"/c_*; do
    [ -d "${d}" ] || continue
    for sub in build/cargo/doc target/doc build/cov target/llvm-cov-target target/debug/incremental; do
      if [ -d "${d}/${sub}" ] && [ -z "$(find "${d}/${sub}" -mmin -10 -print -quit 2>/dev/null)" ]; then
        rm -rf --one-file-system --preserve-root=all "${d}/${sub}" 2>/dev/null || true
      fi
    done
    find "${d}" -maxdepth 3 -name '*.profraw' -mmin +10 -delete 2>/dev/null || true
  done
  if [ -f "${ALLOW}" ] && [ -n "$(find "${ALLOW}" -mmin -120 -print -quit 2>/dev/null)" ]; then
    cwds="$(readlink -f /proc/[0-9]*/cwd 2>/dev/null || true)"
    for d in "${ROOT}"/c_*; do
      [ -d "${d}" ] || continue
      base="$(basename "${d}")"
      grep -qxF "${base}" "${ALLOW}" 2>/dev/null && continue
      printf '%s\n' "${cwds}" | grep -qF "${d}" && continue
      [ -n "$(find "${d}" -mmin -15 -print -quit 2>/dev/null)" ] && continue
      rm -rf --one-file-system --preserve-root=all "${d}" 2>/dev/null || true
    done
  fi
  avail_kb="$(df -Pk "${ROOT}" 2>/dev/null | awk 'NR==2{print $4+0}')"
  avail_inodes="$(df -Pi "${ROOT}" 2>/dev/null | awk 'NR==2{print $4+0}')"
  if { [ "${avail_kb:-0}" -lt 8388608 ] || [ "${avail_inodes:-0}" -lt 150000 ]; } && [ -x "${MBX}" ]; then
    MBX_CACHE_DIR="${ROOT}/.mbx/cache" MBX_GC_MAX_TOTAL_SIZE="1.5GiB" MBX_GC_MIN_FREE_SIZE="8GiB" "${MBX}" gc >/dev/null 2>&1 || true
  fi
  sleep 90
done
EOF_WD
      chmod +x "${wd}.new.$$" 2>/dev/null && mv -f "${wd}.new.$$" "${wd}" || rm -f "${wd}.new.$$"
    fi
    if flock -n "${_mbx_root}/vm_disk_watchdog.lock" true 2>/dev/null; then
      nohup "${wd}" >/dev/null 2>&1 </dev/null &
    fi
  fi
}
zed_disk_guard() { mbx_disk_guard "$@"; }

mbx_prune_worktrees() {
  local repo_dir="${1:-${PWD}}"
  [ -d "${repo_dir}/.git" ] || [ -f "${repo_dir}/.git" ] || return 0
  local main_wt wt
  main_wt="$(cd "${repo_dir}" && git rev-parse --show-toplevel 2>/dev/null || printf '%s' "${repo_dir}")"
  while IFS= read -r wt; do
    [ -n "${wt}" ] || continue
    [ "${wt}" = "${main_wt}" ] && continue
    git -C "${repo_dir}" worktree remove --force "${wt}" >/dev/null 2>&1 || \
      rm -rf --one-file-system --preserve-root=all "${wt}" 2>/dev/null || true
  done < <(git -C "${repo_dir}" worktree list --porcelain 2>/dev/null | awk '/^worktree /{print substr($0, 10)}')
  git -C "${repo_dir}" worktree prune --expire=now >/dev/null 2>&1 || \
    git -C "${repo_dir}" worktree prune >/dev/null 2>&1 || true
}
zed_prune_worktrees() { mbx_prune_worktrees "$@"; }

mbx_cleanup_checkout() {
  mbx_prune_worktrees "${PWD}"
  if [ -x "${_mbx_bin}" ]; then
    MBX_CACHE_DIR="${_mbx_root}/cache" "${_mbx_bin}" clean >/dev/null 2>&1 || true
  fi
  rm -rf --one-file-system --preserve-root=all \
    "${PWD}/build/cov" "${PWD}/build/cargo" "${PWD}/target" 2>/dev/null || true
  find "${PWD}" -maxdepth 3 -name '*.profraw' -delete 2>/dev/null || true
  mbx_disk_guard
}
zed_cleanup_checkout() { mbx_cleanup_checkout "$@"; }

# Call right AFTER writing & verifying the deliverable .zip outside the repo directory.
# Default (one-off session): deletes unused worktrees, build/cov/target trees, temp scratch, AND the checkout.
# --keep-build (reusable session): keeps the checkout and warm build tree while pruning worktrees, docs & cov.
mbx_cleanup_after_zip() {
  local keep_build=0
  if [ "${1:-}" = "--keep-build" ]; then
    keep_build=1
    shift
  fi
  local repo_dir="${1:-${PWD}}"
  if [ -d "${repo_dir}/.git" ] || [ -f "${repo_dir}/.git" ]; then
    mbx_prune_worktrees "${repo_dir}"
    if [ "${keep_build}" -eq 1 ]; then
      rm -rf --one-file-system --preserve-root=all \
        "${repo_dir}/build/cov" "${repo_dir}/build/cargo/doc" "${repo_dir}/target/doc" 2>/dev/null || true
      find "${repo_dir}" -maxdepth 3 -name '*.profraw' -delete 2>/dev/null || true
    else
      (cd "${repo_dir}" && mbx_cleanup_checkout) || true
      if [ "${PWD}" = "${repo_dir}" ]; then
        cd "$(dirname "${repo_dir}")" || true
      fi
      rm -rf --one-file-system --preserve-root=all "${repo_dir}" 2>/dev/null || true
    fi
  fi
  find "${_mbx_shared_root}/.tmp" -mindepth 1 -user "$(id -u)" -delete 2>/dev/null || true
  find /tmp -maxdepth 1 -user "$(id -u)" ! -type s ! -type p ! -name '*.sock' ! -name 'shell*' \( -name 'rustc*' -o -name 'zed_aot_*' -o -name '*.profraw' \) -exec rm -rf -- {} + 2>/dev/null || true
  mbx_disk_guard
}
zed_cleanup_repo_after_zip() { mbx_cleanup_after_zip "$@"; }

if [ -x "${_mbx_bin}" ] && [ -x "${_mbx_shim_dir}/cargo" ]; then
  export MBX_CACHE_DIR="${_mbx_root}/cache"
  export MBX_SHIMS_DIR="${_mbx_root}/shims/${_mbx_proj_slug}"
  export MBX_SHARE_WORKSPACE_ROOT=true
  export MBX_SHARE_OUT_DIR=true
  export MBX_RESTORE_HARDLINK=true
  export MBX_STORE_HARDLINK=true
  export MBX_INCREMENTAL=false
  export MBX_LEARNED_INCREMENTAL=false
  export MBX_SHARED_INCREMENTAL=false
  export MBX_CACHE_LINKS=true
  export MBX_CC=true
  export MBX_SCHEDULER=true
  export MBX_SCHEDULER_CPUS="${MBX_CPUS:-${ZED_MBX_CPUS:-2}}"
  export MBX_SCHEDULER_MEMORY="${MBX_MEMORY:-${ZED_MBX_MEMORY:-3.5GiB}}"
  export MBX_SCHEDULER_PRESSURE=true
  export MBX_SCHEDULER_TESTS=true
  export MBX_GC_AUTO=true
  export MBX_GC_MAX_TOTAL_SIZE="${MBX_MAX_SIZE:-${ZED_MBX_MAX_SIZE:-1.5GiB}}"
  export MBX_GC_MIN_FREE_SIZE="${MBX_MIN_FREE:-${ZED_MBX_MIN_FREE:-8GiB}}"
  export MBX_GC_INTERVAL=30s
  export MBX_TARGET_SEED=true
  export MBX_TARGET_VIEWS=true
  export MBX_TARGET_LANES=true
  export MBX_TARGET_MAX_EXECUTABLE_BUILDS=1
  export MBX_TARGET_PRUNE_OUTDATED_DEPENDENCIES=true
  export MBX_DISPLAY=plain
  export CARGO_BUILD_JOBS="${MBX_CPUS:-${ZED_MBX_CPUS:-2}}"
  unset CARGO_TARGET_DIR
  case ":${PATH}:" in
    *":${_mbx_shim_dir}:"*) ;;
    *) export PATH="${_mbx_shim_dir}:${_mbx_root}/bin:${PATH}" ;;
  esac
  mbx_cargo() { cargo "$@"; }
  mbx_reserve_run() {
    local mem="$1"; shift
    "${_mbx_bin}" reserve --memory "${mem}" --cpus 1 -- "$@"
  }
  zed_cargo() { mbx_cargo "$@"; }
  zed_reserve_run() { mbx_reserve_run "$@"; }
  mbx_disk_guard
  echo "gemini-fleet sandbox build env: mbx active ($("${_mbx_bin}" --version), project=${_mbx_proj_slug}, cache=${MBX_CACHE_DIR}, cargo_home=${CARGO_HOME:-default}, tmp=${TMPDIR:-/tmp}, mem=${MBX_SCHEDULER_MEMORY}, cpus=${MBX_SCHEDULER_CPUS}, gc=${MBX_GC_MAX_TOTAL_SIZE})"
else
  export CARGO_BUILD_JOBS=1
  export CARGO_TARGET_DIR="${_mbx_shared_root}/.shared_target_${_mbx_proj_slug}"
  mbx_cargo() { flock "${_mbx_root}/build.lock" cargo "$@"; }
  mbx_reserve_run() {
    shift
    flock "${_mbx_root}/build.lock" "$@"
  }
  zed_cargo() { mbx_cargo "$@"; }
  zed_reserve_run() { mbx_reserve_run "$@"; }
  echo "gemini-fleet sandbox build env: mbx unavailable, fallback flock + CARGO_TARGET_DIR=${CARGO_TARGET_DIR}"
fi

#!/bin/bash
# Self-test for the lazily bound Vulkan loader of a static build (see vulkan_lazy_selftest.c).
# Run inside the MSYS2 MinGW shell the build used:
#
#   vulkan_lazy_selftest.sh <install prefix> [<real vulkan-1.dll>]
#
# With a real loader DLL (and a driver registered on the machine) the test also brings up an
# instance and a device through it. MAB_SELFTEST_DIR names the scratch directory to use; its
# none/vulkan-1.dll (a loader that refuses to load) is what ffmpeg_smoke.py --vulkan-blocker takes.
set -eu

prefix="$(cd "$1" && pwd)"
real_loader="${2:-}"
here="$(cd "$(dirname "$0")" && pwd)"
work="${MAB_SELFTEST_DIR:-$(mktemp -d)}"
mkdir -p "$work/mock" "$work/none" "$work/system"

export PKG_CONFIG_PATH="$prefix/lib/pkgconfig${PKG_CONFIG_PATH:+:$PKG_CONFIG_PATH}"
libs="$(pkg-config --static --cflags --libs vulkan | tr -d '\r')"
case "$libs" in
    *-lvulkan-1*) ;;
    *) echo "FAIL: pkg-config does not resolve vulkan to the lazy loader: $libs"; exit 1 ;;
esac

cc -O2 -shared -DMOCK_LOADER "$here/vulkan_lazy_selftest.c" -o "$work/mock/vulkan-1.dll"
# A vulkan-1.dll that refuses to load makes any machine look like one without a Vulkan runtime.
cc -O2 -shared -DBLOCKED_LOADER "$here/vulkan_lazy_selftest.c" -o "$work/none/vulkan-1.dll"
# shellcheck disable=SC2086
cc -O2 -static "$here/vulkan_lazy_selftest.c" $libs -o "$work/mock/selftest.exe"
cp "$work/mock/selftest.exe" "$work/none/selftest.exe"
cp "$work/mock/selftest.exe" "$work/system/selftest.exe"

# The point of the exercise: the program must not import the Vulkan DLL.
if objdump -p "$work/mock/selftest.exe" | tr -d '\r' | grep -i "DLL Name: .*vulkan"; then
    echo "FAIL: selftest.exe imports the Vulkan DLL"
    exit 1
fi
echo "selftest.exe does not import vulkan-1.dll"

"$work/mock/selftest.exe" mock
"$work/none/selftest.exe" none
"$work/system/selftest.exe" system
if [ -n "$real_loader" ]; then
    mkdir -p "$work/real"
    cp "$work/mock/selftest.exe" "$work/real/selftest.exe"
    cp "$real_loader" "$work/real/vulkan-1.dll"
    "$work/real/selftest.exe" real
fi

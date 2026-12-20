#!/usr/bin/env bash
# Reproduce the isolated #122 measurements on Debian 13 amd64.
set -euo pipefail
if (( $# > 1 )) || [[ ! ${1:-} =~ ^(ipv4only|full|smoke|markers|matrix(-ipv4only|-full)?)?$ ]]; then
    echo "Usage: $0 [ipv4only|full|smoke|markers|matrix|matrix-ipv4only|matrix-full]" >&2
    exit 2
fi
here=$(cd "$(dirname "$0")" && pwd)
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
cache=${XDG_CACHE_HOME:-$HOME/.cache}/alias122
mkdir -p "$cache"
cache=$(cd "$cache" && pwd)
cd "$work"
fetch() {
    local digest=$1 url=$2 dest="$cache/${2##*/}"
    if [[ ! -s $dest ]]; then
        curl -fsSL --retry 3 "$url" -o download
        mv download "$dest"
    fi
    echo "$digest  $dest" | sha256sum --check --quiet
}
echo "Preparing disposable lab using $cache"
while read -r digest path; do
    fetch "$digest" "https://deb.debian.org/debian/$path"
    dpkg-deb -x "$cache/${path##*/}" root
done < "$here/debs.sha256"
fetch 4f55dc066924bdc234a4b300c7330df4fbd89d42ba180176b6335d4a3c19759b https://github.com/juanfont/headscale/releases/download/v0.29.8/headscale_0.29.8_linux_amd64
fetch c5913f5e0ffe507759df6bdc318c6668b808dd798dd48ccdb085403c3b702eb7 https://pkgs.tailscale.com/stable/tailscale_1.106.6_amd64.tgz
fetch a684484d7477d1437282ee411f4d131d0340aaad60a7868841ebd5d87dd8a0c6 https://github.com/SagerNet/sing-box/releases/download/v1.14.2/sing-box-1.14.2-linux-amd64.tar.gz
mkdir -p vm/{proc,sys,dev,tmp,bin,sbin,lib,lib64,etc/headscale,var/{lib/headscale,run/headscale},run,usr/lib}
cp "$here"/guest/{init,round,config.yaml,base.json,policy.hujson,probe.py,full.py} vm/
mv vm/config.yaml vm/etc/headscale/
cp root/usr/bin/busybox /usr/bin/python3.13 vm/bin/
mv vm/bin/python3.13 vm/bin/python3
cp /usr/sbin/ip vm/sbin/
cp -L /lib64/ld-linux-x86-64.so.2 vm/lib64/
ldd /usr/sbin/ip /usr/bin/python3 | awk '$3 ~ /^\// {print $3}' | sort -u | xargs cp -Lt vm/lib
cp -L /lib/x86_64-linux-gnu/{libdl,libpthread}.so.* vm/lib/
cp -r /usr/lib/python3.13 vm/usr/lib/
find vm/usr/lib -name __pycache__ -prune -exec rm -rf {} +
for mod in tun veth; do xzcat root/usr/lib/modules/*/kernel/drivers/net/$mod.ko.xz > vm/$mod.ko; done
cp "$cache/headscale_0.29.8_linux_amd64" vm/bin/headscale
tar -xzf "$cache/tailscale_1.106.6_amd64.tgz" -C vm/bin --strip-components=1 tailscale_1.106.6_amd64/{tailscale,tailscaled}
strip vm/bin/tailscal*
tar -xzf "$cache/sing-box-1.14.2-linux-amd64.tar.gz" -C vm/bin --strip-components=1 sing-box-1.14.2-linux-amd64/sing-box
chmod +x vm/init vm/bin/headscale
if [[ ${1:-} == smoke || ${1:-} == markers || ${1:-} == matrix* ]]; then
    APP_HOST=lab.invalid python3 "$here/generated.py" "$1"
fi
(cd vm; find . -print0 | ../root/usr/bin/cpio -o -0 -H newc --quiet) > boot.cpio
export LD_LIBRARY_PATH=$PWD/root/usr/lib/x86_64-linux-gnu
root/usr/bin/qemu-system-x86_64 -L root/usr/share/qemu -bios root/usr/share/seabios/bios-256k.bin \
    -nodefaults -no-reboot -machine pc,accel=tcg -cpu max -smp 1 -m 640 -display none -serial stdio \
    -nic none -kernel root/boot/vmlinuz-* -initrd boot.cpio \
    -append "console=ttyS0 quiet ${1:-} panic=-1 rootfstype=ramfs rdinit=/init random.trust_cpu=on loglevel=4" \
    | tee console.log
grep -q '^Lab finished' console.log || { echo 'Guest did not finish the experiment.' >&2; exit 1; }
if [[ ${1:-} == smoke || ${1:-} == markers ]]; then
    python3 -E "$here/check_markers.py" "$1"
fi
if [[ ${1:-} == matrix* ]]; then
    python3 -E "$here/check_matrix.py" "$1"
fi

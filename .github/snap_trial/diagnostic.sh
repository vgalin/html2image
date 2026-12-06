#!/bin/bash
# Where the snap writes its files, and what it can see (temporary trial).
browser="$1"
set -x

ls -la /tmp | grep -i -E 'html2image|probe' || true
ls -laR "$HOME/snap/$browser/common" | head -30 || true
sudo ls -la /tmp/snap-private-tmp/ || true
sudo find /tmp/snap-private-tmp -maxdepth 5 \
  \( -name 'html2image*' -o -name DevToolsActivePort -o -name 'probe*' \) \
  | head -40 || true

# What the snap sees in /tmp and in the home folder.
snap run --shell "$browser" -c \
  'id; ls -la /tmp | head -20; ls -la ~/h2i_pages ~/h2i_temp ~/.h2i_temp' \
  || true

# A raw start, without html2image.
if [ "$browser" = chromium ]; then
  rm -rf /tmp/probe_chromium
  mkdir /tmp/probe_chromium
  /snap/bin/chromium --headless=new --remote-debugging-port=0 \
    --user-data-dir=/tmp/probe_chromium about:blank \
    > "$HOME/h2i_out/probe_chromium.log" 2>&1 &
  pid=$!
  sleep 15
  ps -eo pid,pgid,label:40,args | grep -i '[c]hrom' | head -8
  ls -la /tmp/probe_chromium
  sudo find /tmp/snap-private-tmp -path '*probe_chromium*' \
    -name DevToolsActivePort -exec sh -c 'echo "$1"; cat "$1"' _ {} \;
  ss -ltnp | grep -i chrom || ss -ltn
else
  rm -rf /tmp/probe_firefox
  mkdir /tmp/probe_firefox
  echo 'user_pref("probe.marker", true);' > /tmp/probe_firefox/user.js
  /snap/bin/firefox --headless -no-remote --new-instance \
    --profile /tmp/probe_firefox --remote-debugging-port=9555 about:blank \
    > "$HOME/h2i_out/probe_firefox.log" 2>&1 &
  pid=$!
  sleep 15
  ps -eo pid,pgid,label:40,args | grep -i '[f]irefox' | head -8
  ls -la /tmp/probe_firefox
  sudo find /tmp/snap-private-tmp -path '*probe_firefox*' -maxdepth 6 \
    | head -20
  sudo find /tmp/snap-private-tmp -path '*probe_firefox*' -name prefs.js \
    -exec grep -H probe.marker {} \; || true
  ss -ltnp | grep 9555 || ss -ltn
fi
kill "$pid" 2>/dev/null
sleep 2
pkill -f probe_ || true
cat "$HOME/h2i_out/probe_$browser.log" | tail -20

sudo journalctl -k --no-pager | grep -i 'apparmor="DENIED"' | tail -40 || true
true

# network_shares

Manages NFS (and CIFS) network shares as systemd mount units. Two modes:

- **`trusted-network`** (default, laptops): automount pairs armed by a
  NetworkManager dispatcher while a trusted connection — e.g. the home WiFi —
  is active, cleanly unmounted when the machine leaves that network. Never
  enabled at boot, so an off-home boot never touches the NFS servers.
  Shares addressed by the server's Tailscale IP stay armed off the trusted
  networks too (see "Away from home").
- **`persistent`** (always-on servers): `.automount` units enabled at boot
  (mount on first access), no NetworkManager requirement, no idle unmount.
  Nothing mounts during early boot, so a not-yet-routed NIC can never fail
  the mounts with "Network is unreachable" — they come up on first access.

## How it works

1. Each `shares` entry renders a systemd-escaped `<path>.mount` named from
   the mount path (e.g. `/mnt/media` → `mnt-media.mount`;
   `/srv/media` → `srv-media.mount`), always paired with a `<path>.automount`
   unit (mount-on-first-access). In `trusted-network` mode the automount
   idle-unmounts after `network_shares_idle_timeout`; in `persistent` mode
   the automount is enabled at boot and the `.mount` unit is never
   boot-enabled.
2. Trusted-network mode installs
   `/etc/NetworkManager/dispatcher.d/90-network-shares`, which runs on every
  NM event: while any trusted connection (wifi or wired) is active it starts
  the `.automount` units. Otherwise it stops them and force-unmounts the
  `.mount` units so no stale NFS handles survive a network change, unless
  the share's server is a Tailscale peer (see "Away from home").
  A `network-shares-recheck.timer` re-runs the dispatcher every 30 seconds,
  since Tailscale state changes raise no network event; a run acts and logs
  only when a share's state actually changes.
   Persistent mode installs no dispatcher and removes a leftover one.
   Upgrading a persistent host whose shares are already mounted keeps them
   live: systemd cannot start an automount over an active mount point, so
   the automount is enabled and takes over at the next reboot.
3. Any legacy `/etc/fstab` entry for a managed path is removed — the role
   owns those mount points.

Trusted-network mode requires NetworkManager (`nmcli`). NFS needs
`nfs-utils`/`nfs-common`, CIFS needs `cifs-utils` — all installed by the role.

## Away from home (Tailscale)

A share whose `src` names the server's Tailscale IP (the `100.x.y.z` from
`tailscale status`) is reachable wherever Tailscale is, so the dispatcher
arms it while a trusted connection is active **or** while `tailscale status`
reports Tailscale running and that IP among its peers. LAN-addressed shares
keep the home-only gate, and a server that is not a peer disarms only its
own shares. Use the IP, not the MagicDNS name: MagicDNS can be inactive.

Server side, once per NAS:

- join the tailnet and disable key expiry for that node (an expired key
  drops it silently);
- allow `100.64.0.0/10` in each NFS export (`showmount -e <tailscale-ip>`
  lists the allowed networks) and in the NAS firewall.
- run Tailscale with a TUN device, not userspace networking. In userspace
  mode the NAS sees the mount arriving from localhost with an unprivileged
  port, and `mountd` refuses it ("access denied by server while mounting")
  even though `showmount -e` lists the range. The DSM 7 Synology package
  is in userspace mode by default: enable TUN with the boot-time task from
  [Tailscale's Synology guide](https://tailscale.com/kb/1131/synology)
  (`tailscale configure-host`), and re-run it after each package update.
  Prove any server-side change with a real mount from the client:
  `sudo mount -t nfs -o vers=3,ro <src> /mnt/x`, then unmount.

Tradeoffs:

- LAN traffic now goes through the WireGuard tunnel (MTU 1280, relayed and
  slow behind hard NAT). With kernel WireGuard on both ends, the cost at
  home measured about 5% of gigabit line rate on Unraid (876 vs 926
  Mbit/s) and nothing measurable on the Synology (927 vs 926 Mbit/s).
- `tailscale down` disarms the shares within about 30 seconds (the recheck
  timer); a `hard` mount blocks its callers until Tailscale is back. The
  timer runs the role's copy at `/usr/local/sbin/network-shares-dispatcher`,
  since SELinux (Fedora) does not let systemd execute a file that sits in
  NetworkManager's `dispatcher.d`. NetworkManager itself still runs that one.

This machine's own key expires too, so leave expiry enabled on a laptop
that can be lost and disable it only on the NAS. Once the key has expired,
every Tailscale-addressed share stops working, at home included, until
someone logs in again on the machine. Whenever a share is
Tailscale-addressed, the role installs `tailscale-key-expiry.timer`: a daily
check that fails, and prints why, once the key has fewer than
`network_shares_tailscale_expiry_warn_days` left or Tailscale is not logged
in. Renew with `sudo tailscale up --force-reauth`, run on the machine
itself: over an SSH session that rides Tailscale, the re-authentication
drops the connection.


## Variables

| Variable                                     | Default            | Purpose                                                     |
| -------------------------------------------- | ------------------ | ----------------------------------------------------------- |
| `network_shares_mode`                        | `trusted-network`  | `trusted-network` (NM-gated automounts) or `persistent` (boot-enabled server automounts) |
| `network_shares_config.trusted_connections`  | `[]`               | NM connection names that count as home (`nmcli -g NAME con show --active`) — required in trusted-network mode |
| `network_shares_config.shares`               | `[]`               | Shares: `name`, `src`, `path`, `fstype` (nfs/cifs), `options` |
| `network_shares_idle_timeout`                | `600`              | Seconds idle before an automounted share unmounts (trusted-network mode) |
| `network_shares_tailscale_expiry_warn_days` | `21`               | Days left on this machine's Tailscale key at which the daily `tailscale-key-expiry` check starts failing (installed when a share is Tailscale-addressed) |

An empty `shares` list disables the role entirely.

## Example

```yaml
network_shares_config:
  trusted_connections: [abode]

  shares:
    - name: Media
      src: "192.168.0.6:/volume1/Media"
      path: /mnt/media
      fstype: nfs
      options: "vers=3,soft,timeo=100,noatime"
    - name: Downloads       # no NFS export on the NAS (yet) — stays CIFS
      src: "//192.168.0.6/Downloads"
      path: /mnt/downloads
      fstype: cifs
      options: "credentials=/etc/samba/credentials/perceptor,uid=1000,gid=1000,rw"
```

CIFS credentials files are secrets: create them out-of-band (`chmod 600`,
owned by root) and reference them from `options`. The role never writes
credentials.

## Switching a CIFS share to NFS

Add the NFS export on the server, then flip the share entry to
`fstype: nfs` and an NFS `src`/`options`. Note NFS has no per-connection
credential mapping: files appear owned by their server-side numeric UID,
so client write access depends on server-side export/ownership settings
(all_squash / anonuid on a Synology, `no_root_squash` + matching UIDs
elsewhere).

## Operations

```sh
journalctl -t network-shares            # dispatcher decisions
systemctl status mnt-media.automount    # current gate state
sudo /etc/NetworkManager/dispatcher.d/90-network-shares --apply   # re-evaluate now
systemctl status network-shares-recheck.timer  # periodic re-evaluation
systemctl status tailscale-key-expiry.service  # key expiry check; failed means act on it
```

Shares that time out, or say "No route to host", while their automount is
armed at home: check Tailscale first. The service above reports an expiring
or expired key, and the gate stays armed on a trusted connection whatever
Tailscale is doing.

Removing a share from `shares` stops managing its units but does not
delete them — remove stale `/etc/systemd/system/mnt-*.{mount,automount}`
files by hand, then `systemctl daemon-reload`.

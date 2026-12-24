# sing-box API service

The `api` service lets an administrator watch and control one running
sing-box instance. For example, you can see which connections are open
on a server and close one by its ID. A connection that a phone sends
directly to a website never reaches that server and won't appear there.

## Is Alice using the proxy right now?

Suppose Alice has downloaded 2 GB through a Shadowsocks server. The
Shadowsocks management service (`ssm-api`) can tell you her total and
whether she has an account. The total might be from yesterday.

```text
With only the Shadowsocks management service
  admin --> ssm-api --> Alice has an account and has downloaded 2 GB

With the sing-box API service alongside it
  admin --> ssm-api --> the same account and traffic counters
        --> api     --> Alice has two open connections on this server
```

One phone can open many connections and keep them idle. Two open
connections tell you neither how many devices Alice has nor whether
she's looking at the screen.

## How does the dashboard get updates?

sing-box supports gRPC, a protocol that lets a client call named operations
on a server. Some calls return a stream of updates. A browser can use
gRPC-Web. The sing-box apps for Android, iOS and macOS also offer Remote
Control.

* `SubscribeStatus` reports memory use, connection counts and traffic
  across the instance.
* `SubscribeConnections` sends an initial snapshot followed by changes.
  To count open connections per user, group by inbound and authenticated
  username. Skip entries with a closing timestamp, remove closed IDs and
  rebuild the count whenever the stream sends a reset.
* `CloseConnection` ends one tracked connection. Alice can reconnect if
  she still has access.

Removing Alice through `ssm-api` affects future authentication. In a local
sing-box 1.14.2 test, an existing Shadowsocks TCP transfer continued after
removal. Closing its ID through `api` stopped the transfer. With multiplexing,
several streams share one authenticated tunnel. Closing one stream can
leave that tunnel open.

## Try the dashboard locally

On sing-box 1.14.0 or later, add this entry to the `services` array.
Replace the placeholder with a long random secret before starting.

```json
{
  "type": "api",
  "listen": "127.0.0.1",
  "listen_port": 9091,
  "secret": "REPLACE_WITH_A_RANDOM_SECRET",
  "dashboard": true
}
```

Open `http://127.0.0.1:9091/dashboard/` on the same machine. The first
start needs internet access to download the dashboard unless you supply
its files. In a container, this loopback address belongs to the container.

The secret grants control as well as visibility. An empty secret disables
authentication. Keep the listener private, use [TLS](inbound-tls.md) across
untrusted networks and keep the secret out of ordinary users' profiles.
For a read-only view, have a trusted backend send only the counts to the
browser. Connection details can reveal addresses and domains.

See the [service configuration](https://sing-box.sagernet.org/en/docs/configuration/service/api/)
and the [gRPC operations for sing-box 1.14.2](https://github.com/SagerNet/sing-box/blob/v1.14.2/daemon/started_service.proto).

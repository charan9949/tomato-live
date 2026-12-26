import math
import time


def distance_km(a, b, c, d):
    phi1, phi2 = math.radians(a), math.radians(c)
    x = math.sin((phi2 - phi1) / 2)**2
    x += math.cos(phi1) * math.cos(phi2) * math.sin(math.radians(d-b)/2)**2
    return 6371.0 * 2 * math.asin(min(1.0, math.sqrt(x)))


class Locations:
    def __init__(self, settings, db):
        self.db = db
        self.offline = settings.offline_seconds
        self.geo_recoveries = 0
        self.last_lookup = None
        self.redis = None
        if settings.redis_url:
            import redis
            self.redis = redis.Redis.from_url(settings.redis_url, decode_responses=True,
                                               socket_timeout=3, socket_connect_timeout=3)

    def ping(self, rider, lat, lng, seen=None):
        seen = time.time() if seen is None else seen
        if self.redis:
            # One atomic pipeline: index, heartbeat and expiring latest coordinates.
            with self.redis.pipeline(transaction=True) as p:
                p.geoadd("tomato:geo", (lng, lat, rider))
                p.zadd("tomato:seen", {rider: seen})
                p.hset("tomato:loc:" + rider, mapping={"lat": lat, "lng": lng, "seen_at": seen})
                p.expire("tomato:loc:" + rider, max(300, self.offline * 2))
                p.execute()
        else:
            with self.db.tx(write=True) as tx:
                tx.execute("""INSERT INTO local_locations(rider_id,lat,lng,seen_at)
                VALUES(?,?,?,?) ON CONFLICT(rider_id) DO UPDATE SET
                lat=excluded.lat,lng=excluded.lng,seen_at=excluded.seen_at""", (rider, lat, lng, seen))
        return {"lat": lat, "lng": lng, "seen_at": seen, "online": seen > time.time()-self.offline}

    def get(self, rider):
        if not rider:
            return None
        if self.redis:
            row = self.redis.hgetall("tomato:loc:" + rider)
        else:
            with self.db.tx() as tx:
                row = tx.one("SELECT * FROM local_locations WHERE rider_id=?", (rider,))
        if not row:
            return None
        seen = float(row["seen_at"])
        return {"lat": float(row["lat"]), "lng": float(row["lng"]),
                "seen_at": seen, "online": seen > time.time()-self.offline}

    def nearby(self, lat, lng, radius, now, tx=None):
        cutoff = now-self.offline
        if self.redis:
            # Read candidate IDs and heartbeats from one Redis snapshot.
            ids = self.redis.eval("""
                local ids=redis.call('GEOSEARCH',KEYS[1],'FROMLONLAT',ARGV[1],ARGV[2],
                                     'BYRADIUS',ARGV[3],'km','ASC')
                local online={}
                for _,id in ipairs(ids) do
                    local seen=redis.call('ZSCORE',KEYS[2],id)
                    if seen and tonumber(seen)>tonumber(ARGV[4]) then
                        table.insert(online,id)
                    end
                end
                return online
                """, 2, "tomato:geo", "tomato:seen", lng, lat, radius, cutoff)
            if ids:
                matches = self.distances(ids, lat, lng, radius, cutoff)
                self.last_lookup = "matched" if matches else "stale_or_moved"
                return matches
            # Recover from a missing GEO index using active heartbeats only.
            # The expiring hash must independently confirm freshness and radius.
            active = self.redis.zrangebyscore("tomato:seen", f"({cutoff}", "+inf")
            matches = self.distances(active, lat, lng, radius, cutoff)
            if matches:
                self.geo_recoveries += 1
            self.last_lookup = "recovered" if matches else ("outside_radius" if active else "empty")
            return matches
        rows = tx.all("SELECT * FROM local_locations WHERE seen_at>?", (cutoff,))
        matches = [(r["rider_id"], distance_km(lat, lng, r["lat"], r["lng"])) for r in rows]
        return sorted((x for x in matches if x[1] <= radius), key=lambda x: (x[1], x[0]))

    def distances(self, ids, lat, lng, radius, cutoff):
        matches = []
        for start in range(0, len(ids), 256):
            batch = ids[start:start+256]
            with self.redis.pipeline(transaction=False) as pipe:
                for rider in batch:
                    pipe.hmget("tomato:loc:" + rider, "lat", "lng", "seen_at")
                for rider, (x, y, seen) in zip(batch, pipe.execute()):
                    if x is None or y is None or seen is None or float(seen) <= cutoff:
                        continue
                    distance = distance_km(lat, lng, float(x), float(y))
                    if distance <= radius:
                        matches.append((rider, distance))
        return sorted(matches, key=lambda item: (item[1], item[0]))

    def cleanup(self):
        if self.redis:
            # Lua avoids deleting an index entry just refreshed by another process.
            self.redis.eval("""local ids=redis.call('ZRANGEBYSCORE',KEYS[1],'-inf',ARGV[1],'LIMIT',0,500)
            for _,id in ipairs(ids) do redis.call('ZREM',KEYS[1],id); redis.call('ZREM',KEYS[2],id) end
            return #ids""", 2, "tomato:seen", "tomato:geo", time.time()-max(300, self.offline*2))

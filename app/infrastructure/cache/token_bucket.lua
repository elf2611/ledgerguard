-- Atomic token-bucket rate limiter using Redis server TIME.
-- KEYS[1]: lg:ratelimit:{tenant_id}
-- ARGV[1]: capacity (number)
-- ARGV[2]: refill_rate_per_sec (number)
-- ARGV[3]: requested_tokens (number)
-- ARGV[4]: ttl_seconds (integer)

local key = KEYS[1]
local capacity = tonumber(ARGV[1])
local refill_rate = tonumber(ARGV[2])
local requested = tonumber(ARGV[3])
local ttl_seconds = tonumber(ARGV[4])

local server_time = redis.call('TIME')
local now_ms = (tonumber(server_time[1]) * 1000) + math.floor(tonumber(server_time[2]) / 1000)

local bucket = redis.call('HMGET', key, 'tokens', 'last_refill_ms')
local tokens = tonumber(bucket[1])
local last_refill_ms = tonumber(bucket[2])

if tokens == nil or last_refill_ms == nil then
    tokens = capacity
    last_refill_ms = now_ms
else
    local elapsed_ms = math.max(0, now_ms - last_refill_ms)
    if elapsed_ms > 0 then
        local refill = (elapsed_ms / 1000.0) * refill_rate
        tokens = math.min(capacity, tokens + refill)
        last_refill_ms = now_ms
    end
end

local allowed = 0
local retry_after_sec = 0

if tokens >= requested then
    tokens = tokens - requested
    allowed = 1
else
    local deficit = requested - tokens
    retry_after_sec = math.ceil(deficit / refill_rate)
    if retry_after_sec < 1 then
        retry_after_sec = 1
    end
end

redis.call('HSET', key, 'tokens', tostring(tokens), 'last_refill_ms', tostring(last_refill_ms))
redis.call('EXPIRE', key, ttl_seconds)

return { allowed, math.floor(tokens), retry_after_sec }

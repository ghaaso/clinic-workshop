-- Drill (f) check 5 (G02-20): find two DISTINCT strings with equal hashtext() by brute force, in the
-- shapes the application feeds to pg_advisory_xact_lock(namespace, hashtext(text)):
--   * operations/kernel.py _lock_key: str(uuid) of an idempotency key, namespace 2002
--   * finance/cash.py _lock_reference and finance 0005 clinic_reference_once:
--     'expense:<payee uuid>:<reference key>' / 'receipt:<source>:<reference key>', namespace 2007
-- Read-only: generate_series and hashing only; nothing is created or written.
\set ON_ERROR_STOP on
\echo == idempotency-key shape (a UUID in text form), 400000 random keys ==
SELECT clock_timestamp() AS t0 \gset
WITH g AS MATERIALIZED (SELECT gen_random_uuid()::text AS s FROM generate_series(1, 400000)),
     h AS MATERIALIZED (SELECT s, hashtext(s) AS hv FROM g),
     pairs AS MATERIALIZED (SELECT a.s AS ka, b.s AS kb, a.hv FROM h a JOIN h b ON a.hv = b.hv AND a.s < b.s)
SELECT (SELECT count(*) FROM pairs) AS uuid_pairs,
       (SELECT ka FROM pairs ORDER BY ka LIMIT 1) AS uuid_ka,
       (SELECT kb FROM pairs ORDER BY ka LIMIT 1) AS uuid_kb,
       (SELECT hv FROM pairs ORDER BY ka LIMIT 1) AS uuid_hash,
       round(extract(epoch FROM clock_timestamp() - :'t0'::timestamptz) * 1000) AS uuid_ms \gset
\echo RESULT:uuid_keys_generated=400000
\echo RESULT:uuid_colliding_pairs=:uuid_pairs
\echo RESULT:uuid_key_a=:uuid_ka
\echo RESULT:uuid_key_b=:uuid_kb
\echo RESULT:uuid_shared_hashtext=:uuid_hash
\echo RESULT:uuid_search_ms=:uuid_ms

\echo == reference-key shape: 'expense:<payee uuid>:SYN-REF-<n>', n = 1..400000 (clerk-typed references) ==
SELECT clock_timestamp() AS t0 \gset
WITH g AS MATERIALIZED (
       SELECT 'expense:00000000-0000-4000-8000-000000000001:SYN-REF-' || n AS s FROM generate_series(1, 400000) n),
     h AS MATERIALIZED (SELECT s, hashtext(s) AS hv FROM g),
     pairs AS MATERIALIZED (SELECT a.s AS ka, b.s AS kb, a.hv FROM h a JOIN h b ON a.hv = b.hv AND a.s < b.s)
SELECT (SELECT count(*) FROM pairs) AS ref_pairs,
       (SELECT ka FROM pairs ORDER BY ka LIMIT 1) AS ref_ka,
       (SELECT kb FROM pairs ORDER BY ka LIMIT 1) AS ref_kb,
       (SELECT hv FROM pairs ORDER BY ka LIMIT 1) AS ref_hash,
       round(extract(epoch FROM clock_timestamp() - :'t0'::timestamptz) * 1000) AS ref_ms \gset
\echo RESULT:ref_strings_generated=400000
\echo RESULT:ref_colliding_pairs=:ref_pairs
\echo RESULT:ref_key_a=:ref_ka
\echo RESULT:ref_key_b=:ref_kb
\echo RESULT:ref_shared_hashtext=:ref_hash
\echo RESULT:ref_search_ms=:ref_ms

\echo == the arithmetic (32-bit space, 2^32 = 4294967296) ==
SELECT 'RESULT:expected_pairs_among_400000=' || round(400000.0 * 399999 / 2 / 4294967296, 1);
SELECT 'RESULT:keys_for_50_percent_chance_of_one_collision=' || round(1.1774 * sqrt(4294967296.0));
SELECT 'RESULT:p_new_key_hits_one_inflight_key=' || to_char(1.0 / 4294967296, 'FM0.00EEEE');
SELECT 'RESULT:p_new_key_hits_any_of_10_inflight=' || to_char(10.0 / 4294967296, 'FM0.00EEEE');
SELECT 'RESULT:p_new_key_hits_any_of_100_inflight=' || to_char(100.0 / 4294967296, 'FM0.00EEEE');
SELECT 'RESULT:hashtextextended_available=' || (hashtextextended('x', 0) IS NOT NULL)::text
       || ' (64-bit; pg_advisory_xact_lock(bigint) would take it as one key)';

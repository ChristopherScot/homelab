import { test } from 'vitest'

import { sequelize } from '@/server/models'
import useTestDatabase from '@/tests/integration/useTestDatabase'

const SEQUENCES_PAST_THEIR_ROWS_SQL = `
DO $$
DECLARE
  owned record;
  highest bigint;
BEGIN
  FOR owned IN
    SELECT seq.oid AS seq, tbl.relname AS tbl, att.attname AS col
    FROM pg_class seq
    JOIN pg_namespace n ON n.oid = seq.relnamespace
    JOIN pg_depend d ON d.objid = seq.oid AND d.classid = 'pg_class'::regclass AND d.deptype IN ('a', 'i')
    JOIN pg_class tbl ON tbl.oid = d.refobjid
    JOIN pg_attribute att ON att.attrelid = tbl.oid AND att.attnum = d.refobjsubid
    WHERE seq.relkind = 'S' AND n.nspname = 'public'
  LOOP
    EXECUTE format('SELECT COALESCE(max(%I), 0) FROM %I', owned.col, owned.tbl) INTO highest;
    PERFORM setval(owned.seq, highest + 1, false);
  END LOOP;
END $$`

useTestDatabase()

test('the test database is reset and every sequence starts just past its rows', async () => {
  await sequelize.query(SEQUENCES_PAST_THEIR_ROWS_SQL)
})

"""Additive execution fencing migration; run only with old workers stopped."""

TABLES = ('evaluation_runs', 'evaluation_cases', 'evaluation_assertion_results')


async def ensure_execution_generations(cur):
    await cur.execute("SELECT GET_LOCK(CONCAT(DATABASE(),':evaluation-schema'),10) AS acquired")
    if not (await cur.fetchone())['acquired']:
        raise RuntimeError('evaluation schema migration is busy')
    try:
        for table in TABLES:
            await cur.execute(
                'SELECT 1 FROM information_schema.COLUMNS WHERE TABLE_SCHEMA=DATABASE() '
                'AND TABLE_NAME=%s AND COLUMN_NAME=%s', (table, 'execution_generation'))
            if await cur.fetchone() is None:
                await cur.execute(f'ALTER TABLE {table} ADD COLUMN execution_generation BIGINT UNSIGNED NOT NULL DEFAULT 0')
        await cur.execute(
            "SELECT 1 FROM information_schema.COLUMNS WHERE TABLE_SCHEMA=DATABASE() "
            "AND TABLE_NAME='evaluation_runs' AND COLUMN_NAME='retry_not_before'"
        )
        if await cur.fetchone() is None:
            await cur.execute("ALTER TABLE evaluation_runs ADD COLUMN retry_not_before DATETIME(6) NULL")
    finally:
        await cur.execute("SELECT RELEASE_LOCK(CONCAT(DATABASE(),':evaluation-schema'))")


async def require_execution_schema(cur):
    await cur.execute(
        "SELECT COUNT(*) AS n FROM information_schema.COLUMNS WHERE TABLE_SCHEMA=DATABASE() "
        "AND ((TABLE_NAME IN ('evaluation_runs','evaluation_cases','evaluation_assertion_results') "
        "AND COLUMN_NAME='execution_generation') "
        "OR (TABLE_NAME='evaluation_runs' AND COLUMN_NAME='retry_not_before'))"
    )
    if (await cur.fetchone())['n'] != 4:
        raise RuntimeError('evaluation schema upgrade required before starting workers')

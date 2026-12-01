"""A process heartbeat is deliberately separate from this per-claim controller."""
import asyncio

from agent.evaluation.repository import EvaluationConflictError


async def controlled_execution(repository, run, execute, *, lease_seconds=120):
    token, run_id = run.get('lease_owner'), run['run_id']
    if not token or run.get('status') != 'RUNNING':
        raise EvaluationConflictError('evaluation requires an active worker claim')
    if not 5 <= lease_seconds <= 3600:
        raise ValueError('invalid execution lease duration')

    async def finish_cancelled():
        try:
            await asyncio.wait_for(repository.persist_execution(run_id, token, status='CANCELLED', report={
                'incomplete': True, 'reason': 'cancelled_or_claim_lost'}), timeout=5)
        except Exception:
            pass

    # Check ownership/cancellation before any provider or runner work.
    async def renew():
        return await asyncio.wait_for(
            repository.renew_lease(run_id, worker_id=token, lease_seconds=lease_seconds),
            timeout=min(5, lease_seconds / 3))

    try:
        valid = await renew()
    except Exception:
        return False  # No work started; database recovery retains incomplete provenance.
    if not valid:
        await finish_cancelled()
        return False
    task = asyncio.create_task(execute())
    stopping = False

    async def pulse():
        nonlocal stopping
        try:
            while True:
                await asyncio.sleep(min(2, lease_seconds / 3))
                if not await renew():
                    stopping = True
                    task.cancel()
                    return
        except asyncio.CancelledError:
            raise
        except Exception:
            stopping = True
            task.cancel()

    heartbeat = asyncio.create_task(pulse())
    try:
        return await task
    except EvaluationConflictError:
        return False
    except asyncio.CancelledError:
        await finish_cancelled()
        if not stopping:
            raise  # Process shutdown must not be swallowed as successful work.
        return False
    except Exception as error:
        try:
            return await repository.persist_execution(run_id, token, status='FAILED', report={
                'incomplete': True, 'reason': 'execution_setup_failure',
                'errorType': type(error).__name__})
        except Exception:
            return False
    finally:
        heartbeat.cancel()
        task.cancel()
        await asyncio.gather(heartbeat, task, return_exceptions=True)

"""Machine independent limits on CPU work and memory retention."""

import pytest

from scripts.benchmark_sensor_association import exercise


@pytest.mark.parametrize("kind", ["idle", "unrelated"])
async def test_no_idle_work_or_full_inventory_scans(kind):
    result = await exercise(kind, enabled=True, seconds=60)
    assert result["subscribed"] == 1000
    assert result["evaluations"] == result["worker_batches"] == 0
    assert result["inventory_reads"] == 1
    assert not result["queue_depth"]
    assert result["writes"] == 0


async def test_burst_coalesces_without_losing_signals():
    result = await exercise("storm", enabled=True, seconds=60)
    assert result["callbacks"] == 100
    assert result["worker_batches"] == 1
    assert result["peak_queue"] == 148
    assert 0 < result["evaluations"] <= 1024
    assert result["dropped"] == result["queue_depth"] == 0


async def test_quiet_and_busy_replay_really_have_different_work():
    off = await exercise("typical", enabled=False, seconds=360)
    on = await exercise("typical", enabled=True, seconds=360)
    assert off["inventory_reads"] == off["worker_batches"] == 0
    assert on["callbacks"] >= 20
    assert on["inventory_reads"] == 1
    assert on["candidates"] > 0
    assert on["dropped"] == on["queue_depth"] == on["writes"] == 0
    assert on["worker_batches"] <= on["callbacks"] * 2


async def test_capacity_stays_bounded_when_worker_is_busy():
    result = await exercise("overflow", enabled=True, seconds=60)
    assert result["peak_queue"] == 2048
    assert result["dropped"] == 452
    assert result["queue_depth"] == 0


async def test_dense_noise_avoids_replaying_ambiguous_pairs():
    result = await exercise("noise", enabled=True, seconds=300)
    assert result["candidates"] == 0
    assert result["callbacks"] > 30
    assert result["busy_skipped"] > 0
    assert result["dropped"] == 0


def test_saturated_learner_does_not_rescan_every_pair_during_burst():
    from custom_components.circuitsetup_energy_analyzer import sensor_associations as sa

    class CountScans(dict):
        scans = 0

        def items(self):
            self.scans += 1
            return super().items()

    learner = sa.Learner()
    learner.pairs = CountScans(
        {("other", str(i)): [{"evidence": {"start": 1}}] for i in range(sa.MAX_PAIRS)}
    )
    for i in range(100):
        learner.signal(f"switch.{i}", 100, True)
    for i in range(48):
        learner.step(str(i), 101, 5, 10)
    assert learner.pairs.scans <= 2
    assert len(learner.candidates(101)) == sa.MAX_PAIRS
    learner.signal("switch.new", sa.RETENTION + 110, True)
    learner.step("new", sa.RETENTION + 111, 0, 40)
    assert ("new", "switch.new") in learner.pairs

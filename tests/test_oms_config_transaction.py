import multiprocessing
import os
import signal

import pytest

import oms_config_transaction as transaction


def interrupted_publish(directory, files, expected, stop_after):
    replace = os.replace

    def interrupt(source, destination):
        replace(source, destination)
        if os.path.basename(destination) == stop_after:
            os.kill(os.getpid(), signal.SIGKILL)

    os.replace = interrupt
    transaction.publish(directory, files, expected)


@pytest.mark.parametrize('stop_after', (transaction.JOURNAL,) + transaction.FILES)
def test_first_reader_finishes_exact_decision_after_process_death(tmp_path, stop_after):
    files = {name: ('new-' + name).encode() for name in transaction.FILES}
    for name in files:
        (tmp_path / name).write_bytes(b'old')
    expected = {name: transaction.digest(b'old') for name in files}
    child = multiprocessing.Process(target=interrupted_publish, args=(str(tmp_path), files, expected, stop_after))
    child.start()
    child.join(10)
    assert child.exitcode == -signal.SIGKILL
    for _ in range(2):
        with transaction.consistent_snapshot(str(tmp_path)):
            assert {name: (tmp_path / name).read_bytes() for name in files} == files
    assert not (tmp_path / transaction.JOURNAL).exists()


def test_divergent_contents_block_journal_replay(tmp_path):
    files = {name: b'new' for name in transaction.FILES}
    expected = {name: None for name in files}
    child = multiprocessing.Process(target=interrupted_publish,
                                    args=(str(tmp_path), files, expected, transaction.JOURNAL))
    child.start()
    child.join(10)
    assert child.exitcode == -signal.SIGKILL
    (tmp_path / 'config.yaml').write_bytes(b'concurrent writer')
    with pytest.raises(ValueError, match='disagrees'):
        with transaction.consistent_snapshot(str(tmp_path)):
            pass
    assert not (tmp_path / 'inner_config.yaml').exists()
    assert (tmp_path / transaction.JOURNAL).exists()

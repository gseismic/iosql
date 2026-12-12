from tempfile import TemporaryDirectory
import time
import arrow
import logging
import pytest
from iosql import Database


logging.basicConfig(level=logging.DEBUG, format='%(asctime)s: %(message)s')
logging.getLogger("iosql").setLevel(logging.INFO)

@pytest.mark.skip(reason="Deprecated: old string partition format no longer supported")
def test_select(tmp_path):
    db = Database(f'sqlite://{tmp_path}/demo.sqlite3')
    data = []
    for i in range(0, 10000):
        date = int(arrow.now().shift(seconds=10).timestamp()*1000)
        # date = int(1000*d.shift(hours=i).timestamp()) # format('YYYY-MM-DD HH:MM')
        data.append({'id': i, 'date': date, 'iii10': i*i*i})
    
    print(data[-1], len(data))

    # 5s
    print('insert ...')
    t = time.time()
    use_builtin_partition = True
    db['lrb2'].insert_all(data, pk=['id','date'], 
                         replace=True, 
                         partition='KTStoTSx3600(date)', 
                         use_builtin_partition=use_builtin_partition)
    delta_t2 = time.time() - t
    print('Use builtin_partition end insert', delta_t2)

    print('inserting ...')
    # 15s
    t = time.time()
    # use_builtin_partition = False
    use_builtin_partition = True 
    db['lrb'].insert_all(data, pk=['id','date'], 
                         replace=True, 
                         partition='KTStoTSx3600(date)', 
                         use_builtin_partition=use_builtin_partition)
    delta_t1 = time.time() - t
    print('Not use builtin_partition end insert', delta_t1)
    print(f'Speedup: {delta_t1/delta_t2=}') 


@pytest.mark.skip(reason="Deprecated: old string partition format no longer supported")
def test_multithread(tmp_path):
    # 多线程容易timeout (默认timeout=5)

    import threading
    print('generating ...')
    data = []
    for i in range(0, 20000):
        d = arrow.now().shift(seconds=10)
        date = int(d.timestamp()*1000) # format('YYYY-MM-DD HH:MM')
        data.append({'id': i, 'date': date, 'iii10': i*i*i})

    def thread_insert():
        db = Database(f'sqlite://{tmp_path}/demo.sqlite3')
        # print('current', threading.current_thread())
        # print('insert ...')
        t = time.time()
        use_builtin_partition = True
        db['lrb2'].insert_all(data, pk=['id','date'], 
                              replace=True, partition='KTStoTSx3600(date)', 
                              use_builtin_partition=use_builtin_partition)
        delta_t2 = time.time() - t
        print(f'{threading.current_thread().native_id}: time: {delta_t2}')

    threads = []
    n_threads = 10
    # https://docs.python.org/2/library/sqlite3.html#sqlite3.connect
    for i in range(n_threads):
        threads.append(threading.Thread(target=thread_insert))

    for t in threads:
        # time.sleep(0.1)
        t.start()

    for t in threads:
        # print('waiting ...')
        t.join()



if __name__ == '__main__':
    if 0:
        with TemporaryDirectory() as folder:
            test_select(folder)
    if 1:
        with TemporaryDirectory() as folder:
            test_multithread(folder)

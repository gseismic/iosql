from tempfile import TemporaryDirectory
import pytest
import arrow
import logging
from iosql import Database

logging.basicConfig(level=logging.DEBUG, format='%(asctime)s: %(message)s')
@pytest.mark.skip(reason="Deprecated: old string partition format no longer supported")
def test_simple(tmp_path):
    with Database(f'sqlite://{tmp_path}/finance.sqlite3', verbose=3) as db:
        data = []
        for i in range(0, 7):
            d = arrow.now().shift(days=-10)
            date = d.shift(days=i).format('YYYY-MM-DD HH:MM')
            dic = {'id': i, 'date': date, 'iii10': i*i*i}
            print(dic)
            data.append(dic)

        print('inserting ...')
        partition = 'toYYYYMMDD(date)'
        db['lrb'].insert_all(data, pk=['id','date'], 
                             replace=True, partition=partition)

        data = []
        for i in range(100, 127):
            d = arrow.now().shift(days=-10)
            date = d.shift(days=i).format('YYYY-MM-DD HH:MM')
            data.append({'id': i, 'date': date, 'iii22': i*i*i,
                         'xxx': i+10, 'yyy': 'YYY'
                        })

        db['lrb'].insert_all(data, pk=['id','date'], 
                             replace=True, alter=True, ensure_column=True,
                             partition=partition)

@pytest.mark.skip(reason="Deprecated: old string partition format no longer supported")
def test_create_table(tmp_path):
    db = Database(f'sqlite://{tmp_path}/finance.sqlite3', verbose=1)
    data = []
    for i in range(0, 100):
        d = arrow.now().shift(days=-10)
        date = d.shift(hours=i).format('YYYY-MM-DD HH:MM')
        data.append({'id': i, 'date': date, 'iii10': i*i*i})

    print('inserting ...')
    db['lrb'].insert_all(data, pk=['id','date'], 
                         replace=True, partition='toYYYYMMDD(date)')

    data = []
    for i in range(80, 200):
        d = arrow.now().shift(days=-10)
        date = d.shift(hours=i).format('YYYY-MM-DD HH:MM')
        data.append({'id': i, 'date': date, 'iii22': i*i*i,
                     'xxx': i+10, 'yyy': 'YYY'
                    })

    db['lrb'].insert_all(data, pk=['id','date'], 
                         replace=True, alter=True, ensure_column=True,
                         partition='toYYYYMMDD(date)')


if __name__ == '__main__':
    if 0:
        with TemporaryDirectory() as folder:
            test_simple(folder)
    if 1:
        with TemporaryDirectory() as folder:
            test_create_table(folder)

from tempfile import TemporaryDirectory
import arrow
import logging
from iosql import Database
from iosql.partition.duration import DurationPartition


logging.basicConfig(level=logging.DEBUG, format='%(asctime)s: %(message)s')
logging.getLogger("iosql").setLevel(logging.DEBUG)


def test_select(tmp_path):
    db = Database(f'sqlite://{tmp_path}/finance.sqlite3')

    data = []
    d = arrow.get('2020-01-01')
    min_id, max_id = 0, 60*12*2*3
    for i in range(min_id, max_id):
        date = d.shift(minutes=i)
        dic = {'id': i, 'date': date.timestamp()*1000, 'iii': i*i*i}
        data.append(dic)

    partition = DurationPartition(interval_ms='1day', ts_col='date')
    db['demo'].insert_all(data, pk=['id','date'], 
                           replace=True, ensure_table=True,
                           partition=partition)
    print(db['demo'].table_parts())

    values = db['demo'].select(
        'id,date', 
        where={'field': 'id', 'op': '<', 'value': 3}
    )
    print(values, len(values))
    assert len(values) == 3

    values = db['demo'].select(
        'id,date', 
        where={'field': 'date', 'op': '<', 'value': 1000*arrow.get('2020-01-02').timestamp()}
    )
    print([dict(item) for item in values], len(values))

    values = db['demo'].select(
        'id,date', 
        where={'field': 'date', 'op': 'between_and', 
               'value':
               [arrow.get('2020-01-02 00').timestamp()*1000,
                arrow.get('2020-01-02 01').timestamp()*1000]}
    )
    print(values)
    print([dict(item) for item in values], len(values))
    print(arrow.get(dict(values[0])['date']))
    print(arrow.get(dict(values[-1])['date']))

    db['demo'].create_index('id')
    db.close()


if __name__ == '__main__':
    if 1:
        with TemporaryDirectory() as folder:
            test_select(folder)

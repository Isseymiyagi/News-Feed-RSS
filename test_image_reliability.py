import unittest
from unittest.mock import patch, MagicMock
from psycopg import OperationalError
import image_db_retry as r
from fallback_services import Services

class Reliability(unittest.TestCase):
    @patch('image_db_retry.time.sleep')
    @patch('image_db_retry.get_connection')
    def test_write_retries_without_retrieval(self, connect, sleep):
        connect.side_effect=[OperationalError('lost'),MagicMock()]
        retrieve=MagicMock(return_value='candidate')
        candidate=retrieve()
        write=MagicMock(return_value='saved')
        self.assertEqual(r.db(lambda c:write(c,candidate)),'saved')
        retrieve.assert_called_once();write.assert_called_once()
    @patch('image_db_retry.get_connection')
    def test_quota_not_replayed(self, connect):
        connect.side_effect=OperationalError('lost')
        with self.assertRaises(r.DatabaseUnavailable):r.db(lambda c:None,retry=False)
        connect.assert_called_once()
    @patch('fallback_services.requests.post')
    @patch('fallback_services.db')
    def test_cached_response_no_request(self, db, post):
        db.return_value=({'images':[]},)
        self.assertEqual(Services().call('google','q','url',{}, {},30),({'images':[]},'cache'))
        post.assert_not_called()
if __name__=='__main__':unittest.main()

import unittest,tempfile,os
import app as module
from integrations import QuickBooks
class Tests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(); module.DB=os.path.join(self.temp.name,'test.db'); module.init(); self.c=module.app.test_client()
    def tearDown(self): self.temp.cleanup()
    def token(self):
        with self.c.session_transaction() as s: return s['csrf']
    def test_flow(self):
        self.assertEqual(self.c.get('/').status_code,302)
        self.c.get('/login'); self.c.post('/login',data={'csrf':self.token(),'password':module.PASSWORD}); self.c.get('/')
        self.assertEqual(self.c.post('/links',data={'csrf':self.token(),'description':'Invoice 1','amount':'12.34'}).status_code,302)
        with module.db() as db: row=db.execute('SELECT * FROM links').fetchone()
        path='/p/'+row['id']; self.assertIn(b'$12.34',self.c.get(path).data)
        self.c.post(path,data={'csrf':self.token()})
        with module.db() as db: first=db.execute('SELECT * FROM links').fetchone()
        self.c.post(path,data={'csrf':self.token()})
        with module.db() as db: second=db.execute('SELECT * FROM links').fetchone()
        self.assertEqual(first['transaction_id'],second['transaction_id']); self.assertEqual(second['status'],'paid')
        self.assertIn(b'$12.34',self.c.get('/').data)
    def test_csrf(self): self.assertEqual(self.c.post('/login',data={'password':module.PASSWORD}).status_code,400)
    def test_payload(self): self.assertEqual(QuickBooks.payment_payload('1','2',1234)['TotalAmt'],12.34)
if __name__=='__main__': unittest.main()

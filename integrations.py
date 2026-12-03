"""Isolated sandbox adapters; intentionally not connected to demo routes."""
import requests
from decimal import Decimal

class Helcim:
    def __init__(self, token): self.token=token
    def initialize_checkout(self, cents):
        if not isinstance(cents,int) or cents<=0: raise ValueError('Invalid amount')
        r=requests.post('https://api.helcim.com/v2/helcim-pay/initialize',headers={'api-token':self.token,'accept':'application/json'},json={'paymentType':'purchase','amount':float(Decimal(cents)/100),'currency':'USD','paymentMethod':'cc','confirmationScreen':True},timeout=15)
        r.raise_for_status(); return r.json()

class QuickBooks:
    def __init__(self, realm, access_token):
        if not str(realm).isdigit(): raise ValueError('Invalid realm')
        self.base=f'https://sandbox-quickbooks.api.intuit.com/v3/company/{realm}'
        self.headers={'Authorization':f'Bearer {access_token}','Accept':'application/json'}
    def open_invoices(self, start=1):
        if not isinstance(start,int) or start<1: raise ValueError('Invalid page')
        r=requests.get(self.base+'/query',headers=self.headers,params={'query':f'SELECT * FROM Invoice WHERE Balance > 0 STARTPOSITION {start} MAXRESULTS 100'},timeout=15)
        r.raise_for_status(); return r.json().get('QueryResponse',{}).get('Invoice',[])
    @staticmethod
    def payment_payload(invoice_id, customer_id, cents):
        if not isinstance(cents,int) or cents<=0: raise ValueError('Invalid amount')
        amount=float(Decimal(cents)/100)
        return {'CustomerRef':{'value':str(customer_id)},'TotalAmt':amount,'Line':[{'Amount':amount,'LinkedTxn':[{'TxnId':str(invoice_id),'TxnType':'Invoice'}]}]}

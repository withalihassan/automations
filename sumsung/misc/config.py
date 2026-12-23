import os
# DB config
DB_HOST = os.getenv('DB_HOST', 'srv1001.hstgr.io')
DB_NAME = os.getenv('DB_NAME', 'u773419681_manage_sumsung')
DB_USER = os.getenv('DB_USER', 'u773419681_sumsung')
DB_PASS = os.getenv('DB_PASS', 'wvDzshs9cydwiuTK2tU9')
DB_PORT = int(os.getenv('DB_PORT', '3306'))
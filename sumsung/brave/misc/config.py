import os
# DB config
DB_HOST = os.getenv('DB_HOST', 'database-1.cj8e4u0u2aoh.ap-south-1.rds.amazonaws.com')
DB_NAME = os.getenv('DB_NAME', 'manage_sumsung')
DB_USER = os.getenv('DB_USER', 'admin')
DB_PASS = os.getenv('DB_PASS', 'iRPIhAfKKsAIedz3UiRw')
DB_PORT = int(os.getenv('DB_PORT', '3306'))

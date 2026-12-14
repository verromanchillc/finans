import os
bind = '0.0.0.0:' + os.environ.get('PORT', '8000')
workers = 1
threads = 8
worker_class = 'gthread'
timeout = 45
accesslog = '-'
errorlog = '-'
# Do not preload: the persistent volume is initialized inside the worker.
def post_worker_init(worker):
    from server import start_rates_worker
    start_rates_worker()

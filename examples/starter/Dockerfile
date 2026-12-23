# A Krater job image: Patchwork's PyTorch image plus your code, nothing else.
#
# The base is large, but only the small layer below is yours to build and push. Krater needs `sh` and one of curl, wget
# or Python in the image; this base has them. `latest` gets security updates every week, so build again now and then.
FROM ghcr.io/patchworklabsorg/pytorch:latest

WORKDIR /app
# Add your own dependencies here, before the code, so changing the code doesn't reinstall them:
# COPY requirements.txt .
# RUN pip install --no-cache-dir -r requirements.txt
COPY train.py .

# No CMD or ENTRYPOINT: Krater doesn't run them. The job's command does the work, e.g.
#   cd /app && python train.py --minutes 20

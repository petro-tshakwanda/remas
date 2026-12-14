# Ryu 4.34 needs Python <= 3.9, an old setuptools and eventlet 0.30.2
FROM python:3.9-slim
RUN pip install --no-cache-dir "setuptools==57.5.0" wheel \
 && pip install --no-cache-dir ryu==4.34 eventlet==0.30.2 "paho-mqtt<2" \
 && pip install --no-cache-dir "setuptools==57.5.0"
WORKDIR /app
COPY controller/ /app/controller/
EXPOSE 6653 8080
CMD ["ryu-manager", "--observe-links", "ryu.app.ofctl_rest", "controller/remas_emitter.py"]

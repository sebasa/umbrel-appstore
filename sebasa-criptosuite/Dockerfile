FROM nginx:1.30.6-alpine
COPY index.html /usr/share/nginx/html/
COPY tools/     /usr/share/nginx/html/tools/
COPY nginx.conf /etc/nginx/conf.d/default.conf
EXPOSE 80

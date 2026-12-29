FROM public.ecr.aws/amazonlinux/amazonlinux:2023
RUN dnf install -y amazon-efs-utils nfs-utils python3 python3-pip && pip3 install boto3 && dnf clean all
COPY agent.py /app/agent.py
USER 0
EXPOSE 8080
CMD ["python3", "/app/agent.py"]

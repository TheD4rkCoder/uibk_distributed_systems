# CLARIFICATION: this file was written with an LLM (Claude), based on ex05 and
# https://github.com/alfonsof/terraform-aws-examples/blob/master/code/02-one-server/main.tf
#
# MS3: one VM per role, every VM runs its part of the stack with docker compose (see deploy.sh):
#   core        monitor of the replicated db (pg_auto_failover) + lb (entry point for clients)
#   scheduler   one scheduler + one db data node per VM, var.schedulers VMs (>= 2 for a standby)
#   worker      several worker containers per VM, var.worker_nodes VMs
# All VMs in one availability zone = one default subnet, which the db nodes allow (pg_hba, --pg-hba-lan).

terraform {
  required_providers {
    aws  = { source = "hashicorp/aws", version = "~> 6.0" }
    http = { source = "hashicorp/http", version = "~> 3.0" }
  }
}

provider "aws" {
  region = "us-east-1"
}

# key pair that already exists in the learner lab account: "vockey" (labsuser.pem) or your own
variable "key_name" {
  default = "vockey"
}

variable "schedulers" {
  default = 2
}

variable "availability_zone" {
  default = "us-east-1a"
}

variable "worker_nodes" {
  default = 1
}

# Look up the latest Amazon Linux 2023 AMI like in ex01.
data "aws_ami" "al2023" {
  most_recent = true
  owners      = ["amazon"]

  filter {
    name   = "name"
    values = ["al2023-ami-2023*-x86_64"]
  }
}

# public IP of whoever runs terraform, so only that laptop can reach SSH and the API
data "http" "my_ip" {
  url = "https://checkip.amazonaws.com"
}

resource "aws_security_group" "scheduler" {
  name        = "ds-project-scheduler"
  description = "SSH and scheduler API from my IP"

  ingress {
    description = "SSH"
    from_port   = 22
    to_port     = 22
    protocol    = "tcp"
    cidr_blocks = ["${chomp(data.http.my_ip.response_body)}/32"]
  }

  ingress {
    description = "Scheduler API"
    from_port   = 8000
    to_port     = 8000
    protocol    = "tcp"
    cidr_blocks = ["${chomp(data.http.my_ip.response_body)}/32"]
  }

  # the nodes of the project can talk to each other on every port (needed from MS3 on)
  ingress {
    from_port = 0
    to_port   = 0
    protocol  = "-1"
    self      = true
  }

  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }
}

resource "aws_instance" "core" {
  ami                    = data.aws_ami.al2023.id
  instance_type          = "t3.small" # monitor (postgres) + lb
  key_name               = var.key_name
  availability_zone      = var.availability_zone
  vpc_security_group_ids = [aws_security_group.scheduler.id]
  iam_instance_profile   = "LabInstanceProfile"

  tags = {
    Name = "ds-project-core"
  }
}

resource "aws_instance" "scheduler" {
  count                  = var.schedulers
  ami                    = data.aws_ami.al2023.id
  instance_type          = "t3.small" # scheduler + postgres
  key_name               = var.key_name
  availability_zone      = var.availability_zone
  vpc_security_group_ids = [aws_security_group.scheduler.id]
  iam_instance_profile   = "LabInstanceProfile"

  tags = {
    Name = "ds-project-scheduler-${count.index + 1}"
  }
}

resource "aws_instance" "worker" {
  count                  = var.worker_nodes
  ami                    = data.aws_ami.al2023.id
  instance_type          = "t3.micro"
  key_name               = var.key_name
  availability_zone      = var.availability_zone
  vpc_security_group_ids = [aws_security_group.scheduler.id]
  iam_instance_profile   = "LabInstanceProfile"

  tags = {
    Name = "ds-project-worker-${count.index + 1}"
  }
}

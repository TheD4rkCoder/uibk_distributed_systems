# CLARIFICATION: this file was written with an LLM (Claude), based on ex05 and
# https://github.com/alfonsof/terraform-aws-examples/blob/master/code/02-one-server/main.tf
#
# MS2: one VM that runs the whole stack with docker compose (db, redis, scheduler, workers).
# MS3 will add more VMs (more schedulers / workers, replicated db).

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

resource "aws_instance" "node" {
  ami                    = data.aws_ami.al2023.id
  instance_type          = "t3.small" # 2 GB RAM, t2.micro is too small for postgres + 4 python containers
  key_name               = var.key_name
  vpc_security_group_ids = [aws_security_group.scheduler.id]
  iam_instance_profile   = "LabInstanceProfile"

  tags = {
    Name = "ds-project-node-1"
  }
}

# space separated lists, so deploy.sh can loop over them without jq
output "core_public_ip" {
  description = "Public IP of the core VM (db + lb), the API is at http://<ip>:8000"
  value       = aws_instance.core.public_ip
}

output "core_private_ip" {
  value = aws_instance.core.private_ip
}

output "scheduler_public_ips" {
  value = join(" ", aws_instance.scheduler[*].public_ip)
}

output "scheduler_private_ips" {
  value = join(" ", aws_instance.scheduler[*].private_ip)
}

output "worker_public_ips" {
  value = join(" ", aws_instance.worker[*].public_ip)
}

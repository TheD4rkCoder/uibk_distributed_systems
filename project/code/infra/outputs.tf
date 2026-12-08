output "node_public_ip" {
  description = "Public IP of the node, the API is at http://<ip>:8000"
  value       = aws_instance.node.public_ip
}

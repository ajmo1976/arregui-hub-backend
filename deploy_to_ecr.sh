#!/bin/bash
echo "1. Autenticando Docker con AWS ECR..."
aws ecr get-login-password --region us-east-1 | docker login --username AWS --password-stdin 560475796263.dkr.ecr.us-east-1.amazonaws.com

echo "2. Construyendo la nueva imagen Docker (FORZANDO ARQUITECTURA AMD64 PARA AWS)..."
docker build --platform linux/amd64 -t arregui-hub-backend .

echo "3. Etiquetando la imagen..."
docker tag arregui-hub-backend:latest 560475796263.dkr.ecr.us-east-1.amazonaws.com/arregui-hub-backend:latest

echo "4. Subiendo la imagen a AWS ECR (esto puede tardar unos minutos)..."
docker push 560475796263.dkr.ecr.us-east-1.amazonaws.com/arregui-hub-backend:latest

echo "✅ ¡Listo! La imagen con las correcciones ha sido subida."

#!/usr/bin/env bash
# Create the Nemo VM on Azure (run once, from your laptop, after `az login`).
#   RG=nemo-rg LOCATION=swedencentral SIZE=Standard_B2als_v2 ./provision.sh
# Cost: Standard_B2als_v2 (2 vCPU, 4 GB) is about $30-35/month plus ~$5 for a 64 GB disk and public IP.
set -euo pipefail
RG=${RG:-nemo-rg}
LOCATION=${LOCATION:-swedencentral}
VM=${VM:-nemo-ground}
SIZE=${SIZE:-Standard_B2als_v2}
ADMIN=${ADMIN:-nemo}
MY_IP=$(curl -fsS https://api.ipify.org)

az group create -n "$RG" -l "$LOCATION" -o none
az vm create -g "$RG" -n "$VM" --image Ubuntu2404 --size "$SIZE" \
  --admin-username "$ADMIN" --generate-ssh-keys --os-disk-size-gb 64 \
  --public-ip-sku Standard --nsg-rule NONE -o none
# SSH only from this laptop's current IP; nothing else is exposed.
NSG=$(az network nsg list -g "$RG" --query "[0].name" -o tsv)
az network nsg rule create -g "$RG" --nsg-name "$NSG" -n ssh-from-me --priority 1000 \
  --source-address-prefixes "$MY_IP/32" --destination-port-ranges 22 --access Allow --protocol Tcp -o none
az vm boot-diagnostics enable -g "$RG" -n "$VM" -o none
IP=$(az vm show -d -g "$RG" -n "$VM" --query publicIps -o tsv)
echo "VM ready: ssh $ADMIN@$IP"
echo "Next: HOST=$ADMIN@$IP ./push.sh"

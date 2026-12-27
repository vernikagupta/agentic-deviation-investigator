# Tell Terraform which cloud plugin (provider) to download and use
terraform {
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0" # Any 6.x version
    }
  }
}

# Configure AWS to build all resources in this region
provider "aws" {
  region = "us-east-1"
}

# 1. Create the S3 Bucket
# "investigator_bucket" = local Terraform nickname (used by other blocks below)
# bucket = actual globally unique name inside AWS
resource "aws_s3_bucket" "investigator_bucket" {
  bucket        = "agentic-deviation-investigator-dev-2026"
  force_destroy = true # Allows deleting the bucket even if files are inside (dev only!)

  # Sticky-note labels for organization and cost tracking in AWS
  tags = {
    Name        = "agentic-deviation-investigator"
    Environment = "Dev"
  }
}

# 2. Block all public access (nobody on the internet can read/touch files)
# Same nickname is allowed here because the resource type is different
resource "aws_s3_bucket_public_access_block" "investigator_bucket" {
  bucket = aws_s3_bucket.investigator_bucket.id # Points to the bucket created in step 1

  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

# 3. Enable versioning ("undo history" — keeps old copies on overwrite/delete)
resource "aws_s3_bucket_versioning" "investigator_bucket" {
  bucket = aws_s3_bucket.investigator_bucket.id # Points to the bucket created in step 1

  versioning_configuration {
    status = "Enabled"
  }
}

# 4. Enable explicit server-side encryption (AES256) for files stored at rest
resource "aws_s3_bucket_server_side_encryption_configuration" "investigator_bucket" {
  bucket = aws_s3_bucket.investigator_bucket.id # Points to the bucket created in step 1

  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

# 5. Auto-delete old/deleted versions after 30 days to save storage costs
resource "aws_s3_bucket_lifecycle_configuration" "investigator_bucket" {
  bucket = aws_s3_bucket.investigator_bucket.id # Points to the bucket created in step 1

  # Ensure versioning (step 3) is enabled before applying lifecycle rules
  depends_on = [aws_s3_bucket_versioning.investigator_bucket]

  rule {
    id     = "cleanup-old-versions"
    status = "Enabled"

    filter {} # Applies to all files in the bucket

    # Permanently deletes previous/soft-deleted versions after 30 days
    noncurrent_version_expiration {
      noncurrent_days = 30
    }

    # Cleans up leftover delete markers once all old versions are gone
    expiration {
      expired_object_delete_marker = true
    }
  }
}

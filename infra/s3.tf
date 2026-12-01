terraform {
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
  }
}

provider "aws" {
  region = "us-east-1"
}

# 1. Create the S3 Bucket
resource "aws_s3_bucket" "investigator_bucket" {
  bucket = "agentic-deviation-investigator-dev-2026"
  force_destroy = true

  tags = {
    Name        = "agentic-deviation-investigator"
    Environment = "Dev"
  }
}

# 2. Block all public access
resource "aws_s3_bucket_public_access_block" "investigator_bucket" {
  bucket = aws_s3_bucket.investigator_bucket.id

  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

# 3. Enable versioning
resource "aws_s3_bucket_versioning" "investigator_bucket" {
  bucket = aws_s3_bucket.investigator_bucket.id

  versioning_configuration {
    status = "Enabled"
  }
}

# 4. Enable explicit server-side encryption (AES256)
resource "aws_s3_bucket_server_side_encryption_configuration" "investigator_bucket" {
  bucket = aws_s3_bucket.investigator_bucket.id

  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

# 5. Auto-delete old/deleted versions after 30 days to save storage costs
resource "aws_s3_bucket_lifecycle_configuration" "investigator_bucket" {
  bucket = aws_s3_bucket.investigator_bucket.id

  # Ensure versioning is enabled before applying lifecycle rules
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

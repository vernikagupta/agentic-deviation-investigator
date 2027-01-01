# IAM role for the pipeline: an identity that can ONLY list, read and write our bucket,
# so the pipeline never runs with my admin rights (least privilege).

# check the identity who is calling aws
# (data = look up, creates nothing; gives .account_id and .arn of my user)
data "aws_caller_identity" "current" {}

# Trust policy: only my user may assume the pipeline role
# Direction (who wears who): your local AWS CLI user puts on (assumes) the adi-pipeline-role badge
#   your local user ──(assumes)──▶ adi-pipeline-role
# (data here BUILDS policy text locally; it does not look anything up)
data "aws_iam_policy_document" "pipeline_trust" {
  statement {                    # one rule
    effect  = "Allow"            # allow, not deny
    actions = ["sts:AssumeRole"] # WHAT is allowed: assume (use) this role

    principals {                                           # WHO the rule is for
      type        = "AWS"                                  # a user/account, not an AWS service
      identifiers = [data.aws_caller_identity.current.arn] # my user's ARN, from block 1 (not typed: public repo)
    }
  }
}

# create iam role with name adi-pipeline-role and use pipeline_trust as trust policy
# pipeline is local name for iam role and adi-pipeline-role is role name in aws
# (resource = creates something in AWS)
resource "aws_iam_role" "pipeline" {
  name               = "adi-pipeline-role"                              # name shown in the AWS Console
  assume_role_policy = data.aws_iam_policy_document.pipeline_trust.json # trust policy from above; .json = format AWS expects
}

# Permission rules: what the role may do, and on what (only our bucket; delete ONLY on lock files)
#   s3:ListBucket   → list files
#   s3:GetObject    → read files
#   s3:PutObject    → write/upload files
#   s3:DeleteObject → ONLY for silver/_locks/* and gold/_locks/* (never data!)
data "aws_iam_policy_document" "pipeline_permissions" {
  statement {
    effect    = "Allow"
    actions   = ["s3:ListBucket"]                       # list files = an action on the BUCKET
    resources = [aws_s3_bucket.investigator_bucket.arn] # the bucket itself, so no /*
  }

  statement {
    effect    = "Allow"
    actions   = ["s3:GetObject", "s3:PutObject"]               # read/write = actions on FILES
    resources = ["${aws_s3_bucket.investigator_bucket.arn}/*"] # /* = every file inside the bucket
  }

  # Narrow delete permission: lets Silver/Gold release their own run-lock files without
  # granting delete on any Landing, Bronze, Silver, or Gold data files.
  statement {
    effect  = "Allow"
    actions = ["s3:DeleteObject"]
    resources = [
      "${aws_s3_bucket.investigator_bucket.arn}/silver/_locks/*",
      "${aws_s3_bucket.investigator_bucket.arn}/gold/_locks/*",
    ]
  }
}

# Create the permission policy in AWS from the rules above
# (block 4 only BUILT the rules as text; this resource makes the policy exist in AWS)
resource "aws_iam_policy" "pipeline_s3" {
  name        = "adi-pipeline-s3-access" # name shown in the AWS Console
  description = "Pipeline role: list, read and write the investigator bucket only"
  policy      = data.aws_iam_policy_document.pipeline_permissions.json # the rules from block 4
}

# Attach the policy to the role
# (a policy on its own does nothing until it is attached to an identity)
resource "aws_iam_role_policy_attachment" "pipeline_s3" {
  role       = aws_iam_role.pipeline.name     # WHICH role: block 3
  policy_arn = aws_iam_policy.pipeline_s3.arn # WHICH policy: the one created just above
}

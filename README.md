# Welcome to your CDK Python project!

This is a blank project for CDK development with Python.

The `cdk.json` file tells the CDK Toolkit how to execute your app.

This project is set up like a standard Python project. The initialization
process also creates a virtualenv within this project, stored under the `.venv`
directory. To create the virtualenv it assumes that there is a `python3`
(or `python` for Windows) executable in your path with access to the `venv`
package. If for any reason the automatic creation of the virtualenv fails,
you can create the virtualenv manually.

To manually create a virtualenv on MacOS and Linux:

```
$ python3 -m venv .venv
```

# Notes on virtual environments

This repo has two python environments - one for CDK and the other for the Python lambda.
Currently, our requirements are that:

- both CDK and the lambda function locally
- the lambda functions on AWS with only the necessary modules installed

As a result, we are running:

- a single virtual env locally that uses root/requirements.txt to
  specify modules for both CDK and the lambda.
- a requirements.txt file in lambda directory that contains only the modules for the lambda

In the future, if the benefits became worth the cost of implementation and ongoing overhead,
we could have two virtual environments in the repo root directory - one for CDK and another for
the lambda. This would require switching virtual envs whenever the dev switches focus from CDK
to lambda and vice versa.

# What gets posted

Terms are defined in [GLOSSARY.md](GLOSSARY.md). The gather lambda owns the calendar: it counts
Tuesday-to-Monday weeks from the Tuesday after Labor Day and hands the subject and body to the poster.

| Window | Subject | An Unpriced Game... |
|---|---|---|
| Regular-Season Weeks 1-18 | `Week N: Three-Leg Parlay` | is left out of the post |
| Playoff Rounds | `Wild Card: Pick'em`, `Divisional: Pick'em`, `Conference Championships: Pick'em`, `Super Bowl: Pick'em` | blocks the post |
| Gap week, after the Super Bowl, off-season, or no games | nothing is posted | - |

# Email

Each stack has its own SNS topic (stack output `AlertTopicArn`). CloudFormation creates the topic only;
subscribe once by hand per stack and click the confirmation link, so no address is in the repo:

```
aws sns subscribe --topic-arn <AlertTopicArn> --protocol email --notification-endpoint <you@example.com>
```

- **Prod** emails whenever a post that was due did not go out (Unpriced Game in a Playoff Round, odds API
  down, MFL login or post failure). The email has the reason and the `aws lambda invoke` command to post
  by hand once it is fixed. Nothing retries automatically. A successful post sends nothing.
- **Test** runs a preview every Monday at 22:00 UTC in January and February. It looks two days ahead, so
  it builds exactly what prod will post on Wednesday, posts it to copy league 22744 and emails the round,
  the full post text and a link, or the reason it failed. It is silent unless that Wednesday is in a
  Playoff Round. CI and manual e2e runs never send email.

# Config (SSM Parameter Store)

Both stacks read one SecureString parameter, `/mfl-odds` (free `aws/ssm` key). Prod and the
copy league are owned by the same MFL login, so there is one password in one place.
CloudFormation can't create SecureStrings, so it's created once by hand:

```
{
  "the-odds-api-key": "",
  "mfl-username": "",
  "mfl-password": "",
  "nfl-api-key": ""
}
```

`nfl-api-key` (RapidAPI schedule) is no longer read; the season calendar is computed.


# Stacks

| Stack | League | Schedule | Deployed by |
|---|---|---|---|
| `MflOddsPosterStack` | 15781 (prod) | Wed 22:00 UTC, Sep-Feb | CI, on merge to `main` after e2e passes |
| `MflOddsPosterStackTest` | 22744 (MFL copy league) | Mon 22:00 UTC, Jan-Feb (playoff preview) | CI, on every PR and push to `main` |
| `MflOddsPosterCiStack` | - | - | by hand, once (GitHub OIDC role) |

# Tests

All changes are test-driven: write the failing test first.

- `pytest` runs the unit tests (no network).
- `pytest -m e2e` deploys nothing. It invokes the already-deployed test stack, which posts to
  copy league 22744, then reads the 22744 message board and checks that the post matches.
  Run it locally with `AWS_PROFILE=pmfl pytest -m e2e` after
  `cdk deploy MflOddsPosterStackTest`.
  It refuses to run unless the deployed poster targets league 22744.
  "Notify on new message board post" is turned off for every team in the copy league.
- `E2E_LOOK_AHEAD_DAYS=2 AWS_PROFILE=pmfl pytest -m e2e` builds the post for the window two days from
  now with live odds, e.g. on a Monday to check Wednesday's Playoff Round on the copy league.
- When nothing is due (gap week, off-season) e2e passes by proving no thread was created. An Unpriced
  Game in a Playoff Round fails e2e and names the game.

# CI/CD (`.github/workflows/ci-cd.yaml`)

`test` (lint, unit, synth) -> `e2e` (deploy test stack, run e2e) -> `deploy-prod` (main only).
AWS access is through GitHub OIDC, assuming the `mfl-odds-poster-ci` role (fixed name, ARN hardcoded in `ci-cd.yaml`; no repo variables or secrets).

# Env of Notes

After the init process completes and the virtualenv is created, you can use the following
step to activate your virtualenv.

```
$ source .venv/bin/activate
```

If you are a Windows platform, you would activate the virtualenv like this:

```
% .venv\Scripts\activate.bat
```

Once the virtualenv is activated, you can install the required dependencies.

```
$ pip install -r requirements.txt
```

At this point you can now synthesize the CloudFormation template for this code.

```
$ cdk synth
```

To add additional dependencies, for example other CDK libraries, just add
them to your `setup.py` file and rerun the `pip install -r requirements.txt`
command.

## Useful commands

- `cdk ls` list all stacks in the app
- `cdk synth` emits the synthesized CloudFormation template
- `cdk deploy` deploy this stack to your default AWS account/region
- `cdk diff` compare deployed stack with current state
- `cdk docs` open CDK documentation

Enjoy!

### One-time cleanup after the first lean prod deploy

```
.venv/bin/python scripts/cleanup_old_prod.py           # dry run: shows what would go
.venv/bin/python scripts/cleanup_old_prod.py --apply   # deletes it
```

Removes the old CloudFront log buckets and old lambda/API log groups the previous stack left behind, and closes the
Dependabot PRs superseded by #11. It refuses to run until `MflOddsPosterStack` is `UPDATE_COMPLETE` with the new
lambdas and none of the old resources, and skips anything a live stack still manages.

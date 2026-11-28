const sdk = require("/verdaccio/plugins/verdaccio-aws-s3-storage/node_modules/@aws-sdk/client-s3");
const { S3Client, HeadObjectCommand, PutObjectCommand } = sdk;

const bucket = process.env.AWS_S3_BUCKET;
const key = `${process.env.AWS_S3_KEY_PREFIX || ""}verdaccio-s3-db.json`;
const s3 = new S3Client({
  endpoint: process.env.AWS_ENDPOINT_URL,
  region: process.env.AWS_DEFAULT_REGION,
  forcePathStyle: true,
});

(async () => {
  try {
    await s3.send(new HeadObjectCommand({ Bucket: bucket, Key: key }));
    console.log(`registry database present: s3://${bucket}/${key}`);
  } catch (err) {
    if (err.$metadata?.httpStatusCode !== 404) throw err;
    await s3.send(new PutObjectCommand({
      Bucket: bucket,
      Key: key,
      Body: JSON.stringify({ secret: "", list: [], tokens: [] }),
      ContentType: "application/json",
    }));
    console.log(`registry database seeded: s3://${bucket}/${key}`);
  }
})().catch((err) => {
  console.error(`seeding the registry database failed: ${err.name}: ${err.message}`);
  process.exit(1);
});

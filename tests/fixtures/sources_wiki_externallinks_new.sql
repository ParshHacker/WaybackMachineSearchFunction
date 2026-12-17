-- MySQL dump, newer externallinks schema, invented test data
CREATE TABLE `externallinks` (
  `el_id` int(10) unsigned NOT NULL AUTO_INCREMENT,
  `el_from` int(8) unsigned NOT NULL DEFAULT 0,
  `el_to_domain_index` varbinary(255) NOT NULL DEFAULT '',
  `el_to_path` blob DEFAULT NULL,
  PRIMARY KEY (`el_id`)
) ENGINE=InnoDB DEFAULT CHARSET=binary;
INSERT INTO `externallinks` VALUES (1,100,'https://org.example.www.','/a'),(2,100,'http://com.example.:8080','/p?q=\"x\"'),(3,100,'//net.example.','/rel'),(4,12345,'https://com.example.','/gold'),(5,100,'https://com.example.',NULL),(6,100,'not an index','/x');

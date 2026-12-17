-- MySQL dump, older externallinks schema, invented test data
CREATE TABLE `externallinks` (
  `el_id` int(10) unsigned NOT NULL AUTO_INCREMENT,
  `el_from` int(8) unsigned NOT NULL DEFAULT 0,
  `el_to` blob NOT NULL,
  `el_index` blob NOT NULL,
  `el_index_60` varbinary(60) NOT NULL,
  PRIMARY KEY (`el_id`)
) ENGINE=InnoDB DEFAULT CHARSET=binary;
INSERT INTO `externallinks` VALUES (1,100,'http://www.example.com/a?x=1&y=\'2\'','http://com.example.www./a?x=1&y=\'2\'','http://com.example.www./a'),(2,12345,'http://example.com/gold','http://com.example./gold',''),(3,999,'http://example.com/orphan',NULL,''),(4,100,'ftp://example.com/f','ftp://com.example./f',''),(5,100,'http://blocked.example.com/p','http://com.example.blocked./p',''),(6,101,'http://example.com/talk','http://com.example./talk',''),(7,102,'https://example.org/tab\there\\path','https://org.example./tab',''),(8,100,'http://www.example.com/a?x=1&y=\'2\'','',''),(9,103,'https://example.net/q','','');
